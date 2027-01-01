#!/usr/bin/env python3
"""Actualiza el radar de fondos/ETF sin usar IA.

Descarga precios diarios públicos de Yahoo Finance, convierte a euros,
calcula métricas y una puntuación transparente por categoría y genera
site/data.json. Pensado para ejecutarse a diario en GitHub Actions o
en un programador local; no llama a ningún modelo de IA.
"""
import bisect, concurrent.futures, datetime as dt, json, math, os, statistics, sys, time, urllib.request
from pathlib import Path
from universe import PRODUCTS, CATEGORIES, AVAILABILITY

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "site" / "data.json"
CACHE = ROOT / "data" / "price-cache.json"
UA = {"User-Agent": "Mozilla/5.0 (compatible; FundRadar/1.0)"}

def fetch_chart(symbol):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.request.quote(symbol)}?range=10y&interval=1d&events=div,splits"
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=25) as r:
                payload = json.load(r)
            result = payload["chart"]["result"][0]
            meta = result.get("meta", {})
            ts = result.get("timestamp", [])
            indicators = result.get("indicators", {})
            adj = (indicators.get("adjclose") or [{}])[0].get("adjclose")
            close = (indicators.get("quote") or [{}])[0].get("close")
            prices = adj if adj and any(x is not None for x in adj) else close
            series = []
            for t, p in zip(ts, prices or []):
                if p is not None and p > 0:
                    series.append([dt.datetime.fromtimestamp(t, dt.timezone.utc).date().isoformat(), float(p)])
            if len(series) < 60:
                raise ValueError("historial insuficiente")
            # Rentabilidad por dividendo: reparto de los ultimos 365 dias / precio.
            divs = (result.get("events") or {}).get("dividends") or {}
            last_close = next((x for x in reversed(close or []) if x), None)
            cutoff = ts[-1] - 365*86400 if ts else 0
            # Yahoo duplica a veces un dividendo en dias consecutivos con el
            # mismo importe (detectado en JEPG: yield 8,7% frente a ~8,0%).
            # Se salta el duplicado a <=3 dias con importe identico, el mismo
            # criterio que ya usaba la cartera cash flow.
            div_events = []
            for v in sorted(divs.values(), key=lambda v: int(v.get("date", 0))):
                d0, amt = int(v.get("date", 0)), float(v.get("amount", 0))
                if div_events and d0 - div_events[-1][0] <= 3*86400 and abs(amt - div_events[-1][1]) < 1e-9:
                    continue
                div_events.append((d0, amt))
            paid = sum(amt for d0, amt in div_events if d0 >= cutoff)
            div_yield = paid/last_close if paid and last_close else None
            div_list = sorted([dt.datetime.fromtimestamp(d0, dt.timezone.utc).date().isoformat(), amt] for d0, amt in div_events)
            close_series = [[dt.datetime.fromtimestamp(t, dt.timezone.utc).date().isoformat(), float(p)] for t, p in zip(ts, close or []) if p]
            return {"symbol": symbol, "currency": meta.get("currency", "EUR"), "dividends": div_list, "close_series": close_series,
                    "exchange": meta.get("fullExchangeName") or meta.get("exchangeName"),
                    "adjusted": bool(adj and any(x is not None for x in adj)), "div_yield": div_yield,
                    "series": series, "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat()}
        except Exception as e:
            last = e
            time.sleep(1 + attempt)
    raise RuntimeError(f"{symbol}: {last}")

def fx_map(symbol):
    raw = fetch_chart(symbol)
    return {d: p for d, p in raw["series"]}

def to_eur(raw, fx):
    cur = raw["currency"]
    scale = 0.01 if cur == "GBp" else 1.0
    if cur == "GBp":
        cur = "GBP"
    if cur == "EUR":
        return [(dt.date.fromisoformat(d), p) for d, p in raw["series"]]
    rates = fx.get(cur)
    if not rates:
        raise ValueError(f"sin tipo de cambio para {cur}")
    out, last_rate = [], None
    rate_dates = sorted(rates)
    for d, p in raw["series"]:
        # EURUSD=X cotiza USD por EUR; EURGBP/EURCHF, divisa por EUR.
        if d in rates:
            last_rate = rates[d]
        else:
            i = bisect.bisect_right(rate_dates, d) - 1
            last_rate = rates[rate_dates[i]] if i >= 0 else None
        if last_rate:
            out.append((dt.date.fromisoformat(d), p * scale / last_rate))
    return out

def price_on_or_before(series, target):
    dates = [d for d, _ in series]
    i = bisect.bisect_right(dates, target) - 1
    return series[i] if i >= 0 else None

def ret(series, days=None, start=None):
    end_date, end_price = series[-1]
    target = start or (end_date - dt.timedelta(days=days))
    got = price_on_or_before(series, target)
    if not got or got[0] == end_date:
        return None
    return end_price / got[1] - 1

def ann(cumulative, years):
    if cumulative is None or cumulative <= -1:
        return None
    return (1 + cumulative) ** (1 / years) - 1

def clean_series(series):
    """Corrige splits no ajustados: saltos diarios extremos y persistentes."""
    out = list(series)
    for i in range(1, len(out)):
        ratio = out[i][1] / out[i-1][1]
        if ratio < 0.55 or ratio > 1.8:
            out = [(d, p*ratio) if j < i else (d, p) for j, (d, p) in enumerate(out)]
    return out

def metrics(series):
    series = clean_series(series)
    end = series[-1][0]
    ytd = ret(series, start=dt.date(end.year - 1, 12, 31))
    r7 = ret(series, 7)
    r1, r3, r5 = ret(series, 365), ret(series, 365*3), ret(series, 365*5)
    r10 = ret(series, 365*10)
    a3, a5, a10 = ann(r3, 3), ann(r5, 5), ann(r10, 10)
    # Volatilidad 3 años con rendimientos diarios.
    def volatility(years):
        cutoff = end - dt.timedelta(days=365*years)
        pts = [p for d, p in series if d >= cutoff]
        daily = [math.log(pts[i]/pts[i-1]) for i in range(1, len(pts)) if pts[i-1] > 0]
        return statistics.pstdev(daily) * math.sqrt(252) if len(daily) > 60 else None
    vol = volatility(3)
    vol1, vol5 = volatility(1), volatility(5)
    # Caída máxima 5 años.
    pts5 = [(d, p) for d, p in series if d >= end - dt.timedelta(days=365*5)]
    peak, maxdd = -1, 0
    for _, p in pts5:
        peak = max(peak, p)
        maxdd = min(maxdd, p/peak - 1)
    # Peor ventana móvil de 12 meses dentro de 5 años.
    worst12 = None
    dates = [d for d, _ in series]
    for d, p in pts5:
        j = bisect.bisect_right(dates, d - dt.timedelta(days=365)) - 1
        if j >= 0 and dates[j] >= end - dt.timedelta(days=365*6):
            v = p / series[j][1] - 1
            worst12 = v if worst12 is None else min(worst12, v)
    # Constancia: ventanas móviles de 3 años positivas, muestreo mensual.
    pos = total = 0
    for d, p in pts5[::21]:
        j = bisect.bisect_right(dates, d - dt.timedelta(days=365*3)) - 1
        if j >= 0:
            total += 1
            pos += 1 if p > series[j][1] else 0
    rolling_pos = pos/total if total else None
    # Años naturales completos positivos.
    cal = []
    for y in range(end.year-10, end.year):
        a = price_on_or_before(series, dt.date(y-1, 12, 31))
        b = price_on_or_before(series, dt.date(y, 12, 31))
        if a and b and a[0].year < y and b[0].year == y:
            cal.append(b[1]/a[1]-1)
        else:
            cal.append(None)
    cal_vals=[x for x in cal if x is not None]
    cal_pos = sum(1 for x in cal_vals if x > 0)/len(cal_vals) if cal_vals else None
    consistency = None
    vals = [x for x in [rolling_pos, cal_pos] if x is not None]
    if vals:
        consistency = sum(vals)/len(vals)
    base_ann = a5 if a5 is not None else a3
    sharpe = (base_ann - 0.02)/vol if base_ann is not None and vol else None
    calmar = base_ann/abs(maxdd) if base_ann is not None and maxdd < 0 else None
    years = (end - series[0][0]).days/365.25
    # Rentabilidad anualizada de largo plazo: 10 años o todo el historial si es >=8.
    if years < 9.9:
        a10 = None
    return {"ytd": ytd, "r7": r7, "r1": r1, "r3": r3, "r5": r5, "ann3": a3, "ann5": a5,
            "vol1": vol1, "vol3": vol, "vol5": vol5, "r10": r10, "ann10": a10, "maxdd5": maxdd, "worst12": worst12,
            "consistency": consistency, "calendar": cal, "sharpe": sharpe,
            "calmar": calmar, "history_years": years, "last_date": end.isoformat(),
            "last_price_eur": series[-1][1]}

def percentile(values, value, higher=True):
    vals = sorted(v for v in values if v is not None)
    if value is None or not vals:
        return 50.0
    below = sum(1 for v in vals if v < value)
    equal = sum(1 for v in vals if v == value)
    pct = (below + 0.5*equal) / len(vals) * 100
    return pct if higher else 100-pct

def score_category(items, cid=""):
    # En categorías con pocos candidatos, el percentil exagera diferencias:
    # se encoge hacia 50 según el tamaño (n/(n+3)) para no premiar ruido.
    shrink = len(items) / (len(items) + 3)
    def pct(key, item, higher=True):
        raw = percentile([x["metrics"].get(key) for x in items], item["metrics"].get(key), higher)
        return 50 + (raw - 50) * shrink
    for x in items:
        m = x["metrics"]
        recent = (pct("r1", x) + pct("ytd", x)) / 2
        efficiency = (pct("sharpe", x) + pct("calmar", x)) / 2
        # Pesos: rentabilidad y constancia 50, riesgo 32, comisiones 10, calidad 8.
        ter_pct = 50 + (percentile([y["ter"] for y in items], x["ter"], False) - 50) * shrink
        def long_val(y):
            mm = y["metrics"]
            if mm["history_years"] >= 9.9 and mm["ann10"] is not None:
                return mm["ann10"]
            return mm["ann5"] if mm["ann5"] is not None else mm["ann3"]
        reliability = min(m["history_years"], 10) / 10
        long_pct = 50 + (percentile([long_val(y) for y in items], long_val(x)) - 50) * shrink * reliability
        # Pesos por familia (auditoria 2026-12-14): coste alto donde el activo
        # subyacente es identico; constancia/caida en activa y mixtos; riesgo
        # dominante en monetarios. Sin momento reciente.
        def family(cid):
            if cid.startswith("dividendos"):
                return "dividendos"
            if cid.startswith("gestion_activa"):
                return "activa"
            if cid.startswith("mixtos"):
                return "mixtos"
            if cid.startswith("rf_monetarios") or cid.startswith("rf_euro_corto"):
                return "monetarios"
            if cid.startswith("rf_"):
                return "renta_fija"
            if cid.startswith("inmobiliario"):
                return "inmobiliario"
            if cid.startswith("cripto"):
                return "cripto"
            if any(k in cid for k in ("oro", "plata", "platino", "cobre", "gas", "mineras", "materias", "recursos", "petroleo", "agricultura")):
                return "materias"
            return "renta_variable"
        WEIGHTS = {
            "renta_variable": {"long": 0.240, "ann3": .06, "cons": .08, "eff": .10, "vol": .08, "dd": .12, "worst": .04, "ter": .24, "qual": 0.040},
            "activa": {"long": 0.270, "ann3": .08, "cons": .12, "eff": .12, "vol": .06, "dd": .14, "worst": .04, "ter": .12, "qual": 0.050},
            "dividendos": {"long": 0.150, "ann3": .03, "cons": .08, "eff": .07, "vol": .07, "dd": .11, "worst": .03, "ter": .07, "yield": .36, "qual": 0.030},
            "monetarios": {"long": 0.120, "ann3": .10, "cons": .06, "eff": .04, "vol": .22, "dd": .22, "worst": .08, "ter": .14, "qual": 0.020},
            "renta_fija": {"long": 0.180, "ann3": .06, "cons": .10, "eff": .10, "vol": .14, "dd": .16, "worst": .06, "ter": .16, "qual": 0.040},
            "mixtos": {"long": 0.220, "ann3": .06, "cons": .12, "eff": .12, "vol": .10, "dd": .16, "worst": .06, "ter": .12, "qual": 0.040},
            "inmobiliario": {"long": 0.220, "ann3": .06, "cons": .10, "eff": .10, "vol": .08, "dd": .14, "worst": .04, "ter": .14, "yield": .08, "qual": 0.040},
            "materias": {"long": 0.220, "ann3": .06, "cons": .06, "eff": .10, "vol": .06, "dd": .12, "worst": .04, "ter": .28, "qual": 0.060},
            "cripto": {"long": 0.200, "ann3": .06, "cons": .04, "eff": .10, "vol": .08, "dd": .16, "worst": .06, "ter": .24, "qual": 0.060},
        }
        w = WEIGHTS[family(cid)]
        freshness = 2 if (dt.date.today() - dt.date.fromisoformat(m["last_date"])).days <= 7 else 1
        quality = x["quality"]/5*4 + min(m["history_years"], 5)/5*2 + freshness
        if not x["adjusted"] and x["distribution"] == "Reparto":
            quality = max(0, quality-2)
        # Magnitud, no solo orden: si las comisiones de la categoria son casi
        # iguales, su diferencia no debe mover la nota como si fuera enorme.
        ters = sorted(y["ter"] for y in items if y["ter"] is not None)
        med_ter = ters[len(ters)//2] if ters else x["ter"]
        ter_mag = max(0, min(100, 50 + (med_ter - x["ter"]) / max(ters[-1]-ters[0], 0.30) * 50)) if ters else 50
        ter_score = 0.5 * ter_pct + 0.5 * (50 + (ter_mag - 50) * shrink)
        # Reparto sostenible: por encima del 12 % no se premia mas, porque
        # ese exceso suele ser devolucion de capital que deteriora el precio.
        def eff_yield(y):
            v = y["metrics"].get("div_yield")
            return min(v, 0.12) if v is not None else None
        yields = sorted(eff_yield(y) for y in items if eff_yield(y) is not None)
        if yields and eff_yield(x) is not None:
            med_y = yields[len(yields)//2]
            y_mag = max(0, min(100, 50 + (eff_yield(x) - med_y) / max(yields[-1]-yields[0], 0.04) * 50))
            y_pct = 50 + (percentile([eff_yield(y) for y in items], eff_yield(x)) - 50) * shrink
            yield_score = 0.5 * y_pct + 0.5 * (50 + (y_mag - 50) * shrink)
            # Penaliza deterioro: si reparte mucho pero la rentabilidad total
            # (con dividendos) es negativa, parte del reparto es capital.
            if m.get("div_yield") and m["div_yield"] > 0.12 and (m.get("r1") or 0) < 0:
                yield_score = max(0, yield_score - min(40, abs(m["r1"]) * 100))
        else:
            yield_score = pct("div_yield", x)
        ann3_score = pct("ann3", x) if (m.get("ann5") is not None or m.get("ann10") is not None) else 50
        vals = {
            "long": long_pct, "ann3": ann3_score, "cons": pct("consistency", x),
            "eff": efficiency, "vol": pct("vol3", x, False), "dd": pct("maxdd5", x),
            "worst": pct("worst12", x), "ter": ter_score, "yield": yield_score,
            "qual": quality / 8 * 100,
        }
        labels = {"long": "Rentabilidad largo plazo", "ann3": "Rentabilidad 3 años",
                  "cons": "Constancia", "eff": "Eficiencia riesgo-rentabilidad",
                  "vol": "Volatilidad contenida", "dd": "Caída máxima contenida",
                  "worst": "Peor año contenido", "ter": "Comisiones bajas",
                  "yield": "Reparto (dividendo)", "qual": "Calidad práctica"}
        parts = {labels[k]: vals[k] * wt for k, wt in w.items()}
        total = sum(parts.values())
        provisional = m["history_years"] < 5
        cap = 55 if m["history_years"] < 3 else 68 if provisional else None
        if cap is not None and total > cap:
            parts = {k: v * cap / total for k, v in parts.items()}
            total = cap
        x["score"] = round(total, 1)
        x["provisional"] = provisional
        x["components"] = {k: round(v, 1) for k, v in parts.items()}
        # Fortalezas/debilidades relativas para explicar sin IA.
        rel = {
            "rentabilidad a largo plazo": long_pct, "rentabilidad a 3 años": pct("ann3", x),
            "constancia": pct("consistency", x), "volatilidad contenida": pct("vol3", x, False),
            "caída máxima contenida": pct("maxdd5", x), "comisiones bajas": ter_pct,
            "eficiencia riesgo-rentabilidad": efficiency,
        }
        x["strengths"] = [k for k, v in sorted(rel.items(), key=lambda kv: -kv[1]) if v >= 70][:3]
        x["weaknesses"] = [k for k, v in sorted(rel.items(), key=lambda kv: kv[1]) if v <= 35][:2]
    items.sort(key=lambda x: -x["score"])
    # Solo duplicado exacto de ISIN dentro de la categoria. Antes se
    # deduplicaba por nombre normalizado y eso ocultaba la clase Acc o Dist
    # de cada par (VWCE, S&P 500, LifeStrategy): auditoria 2026-12-27.
    seen, deduped = set(), []
    for x in items:
        if x["isin"] in seen:
            continue
        seen.add(x["isin"])
        deduped.append(x)
    items = deduped
    for i, x in enumerate(items, 1):
        x["rank"] = i
        if x["strengths"]:
            x["why"] = "Destaca en " + ", ".join(x["strengths"]) + " frente a su categoría."
        else:
            x["why"] = "Equilibrio general sin un factor dominante."
        if x["weaknesses"]:
            x["why"] += " A vigilar: " + ", ".join(x["weaknesses"]) + "."
        if x["provisional"]:
            x["why"] += " Nota provisional por historial inferior a 5 años."
    return items


# Duración aproximada típica por categoría de renta fija (años). Orientativa:
# sirve para comparar sensibilidad a tipos dentro de la categoría, no es el
# dato oficial de cada fondo. Sobrescrituras por ticker cuando el plazo manda.
DURATION_BY_CAT = {
    "rf_monetarios": 0.1, "rf_euro_corto": 1.9, "rf_euro": 6.8,
    "rf_global_cubierta": 6.5, "rf_credito_ig": 4.5, "rf_credito_usd_cubierta": 6.8,
    "rf_high_yield": 3.0, "rf_emergente": 5.0, "rf_emergente_cubierta": 6.0,
    "rf_inflacion": 7.0, "rf_flexible": 5.0, "rf_tesoro_usa": 7.0,
}
DURATION_BY_TICKER = {"TR7A.DE": 4.4, "TRDX.DE": 7.6, "IS04.DE": 15.5}

# --- Cartera modelo: 6 huecos, rotacion trimestral por regla ---
# Revisada 2026-12-15 con backtest 2019-2026 (rotación trimestral, misma
# regla de selección): núcleo 60 / value 15 / oro 10 / opciones 10 / tech 5
# dio +12,8 % anual, volatilidad 13,9 % y caída máxima -30,8 %, frente a
# +11,5 % / 16,1 % / -33,1 % del índice mundial y +12,3 % / 15,2 % / -32,1 %
# de la versión anterior (con emergentes y satélite contrario).
MODEL_SLOTS = [
    ("nucleo_global_desarrollado", 0.45, "Núcleo: renta variable mundial"),
    ("rv_emergentes", 0.05, "Emergentes: China, India y demás"),
    ("value_global", 0.15, "Value: aguanta mejor las caídas"),
    ("oro_fisico", 0.10, "Oro físico: refugio"),
    ("tecnologia_global", 0.15, "Tecnología global: acelerador"),
    ("cripto_bitcoin", 0.10, "Bitcoin: activo distinto"),
]

def _price_at(series, day):
    v = None
    for d, p in series:
        if d > day: break
        v = p
    return v

# Correccion de la revision del 2026-12-30, efectiva desde la revision
# trimestral del 2027-01-01 para no reescribir la simulacion historica ya
# publicada ni mover las cifras sobre las que Borja esta decidiendo:
# 1) la histeresis fiscal reconoce cualquier fondo traspasable
#    ("Fondo indexado" / "Fondo activo"), no solo el tipo exacto "Fondo";
# 2) ningun producto nuevo entra en la cartera modelo o la simple sin
#    disponibilidad evidenciada en Trade Republic o MyInvestor. El actual
#    puede quedarse aunque este sin confirmar (hoy, Xetra-Gold), y si un
#    hueco no tiene ningun producto evidenciado se mantiene el criterio
#    anterior en ese hueco, marcado "Sin confirmar" en la app.
# El patrimonio minimo no se puede aplicar como puerta dura todavia: el
# universo no guarda el patrimonio de forma sistematica. Queda para la
# revision mensual, sin inventar el dato.
ROTATION_FIX_FROM = dt.date(2027, 1, 1)

def _evidenced(x):
    return x.get("availability") not in (None, "", "Sin confirmar")

def _pick_at(items, series_by_ticker, day, incumbent=None):
    """Mejor del hueco en esa fecha: rentabilidad 3 años menos volatilidad."""
    if day >= ROTATION_FIX_FROM:
        evidenced = [x for x in items if _evidenced(x)]
        if incumbent:
            eligible = [x for x in items
                        if x["name"] == incumbent or _evidenced(x)]
        elif evidenced:
            eligible = evidenced
        else:
            eligible = items
        items = eligible or items
    # Preferencia expresa Borja bitcoin: iShares (BlackRock) por confianza
    # y liquidez, desde que existe (2025). Antes, el mejor disponible.
    for x in items:
        if x["name"].startswith("iShares Bitcoin ETP") and day >= dt.date(2025,4,1):
            return x
    best, best_score = None, None
    for x in items:
        s = series_by_ticker.get(x["ticker"])
        if not s: continue
        p_now = _price_at(s, day)
        p_3y = _price_at(s, day - dt.timedelta(days=365*3))
        if not p_now or not p_3y: continue
        ann3 = (p_now/p_3y) ** (1/3) - 1
        pts = [p for d, p in s if day - dt.timedelta(days=365) <= d <= day]
        if len(pts) < 60: continue
        daily = [math.log(pts[i]/pts[i-1]) for i in range(1, len(pts))]
        vol = statistics.pstdev(daily) * math.sqrt(252)
        score = ann3 - 1.0 * vol
        # Histeresis fiscal: el fondo actual se queda salvo que otro lo supere
        # con claridad; rotar ETFs tributa en Espana (sin traspaso gratuito).
        # Preferencia fiscal (Borja, 2026-12-16): si en el hueco hay fondo
        # indexado comparable, se prefiere al ETF por el traspaso sin tributar.
        if x.get("type") in ("Fondo", "Fondo indexado"):
            score += 0.04
        # Preferencia expresa de Borja (2026-12-16): nucleo en Fidelity MSCI
        # World Index P-Acc-EUR, fondo indexado barato y traspasable.
        if x["name"].startswith("Fidelity MSCI World Index"):
            score += 0.03
        # Emergentes: Borja descarta el Franklin por patrimonio minimo (11,6 M);
        # preferencia por el iShares Core MSCI EM IMI, grande y liquido.
        if x["name"].startswith("iShares Bitcoin ETP"):
            score += 0.05
        if x["name"].startswith("Franklin FTSE Emerging"):
            score -= 0.10
        if x["name"].startswith("iShares Core MSCI EM IMI"):
            score += 0.01
        if incumbent and x["name"] == incumbent:
            # Fondos: traspaso sin tributar, margen pequeno. ETFs/ETCs: margen
            # amplio, porque vender tributa. Antes de 2027 se conserva la
            # regla historica tal como se publico.
            if day >= ROTATION_FIX_FROM:
                is_fund = (x.get("type") or "").startswith("Fondo")
            else:
                is_fund = x.get("type") == "Fondo"
            score += 0.01 if is_fund else 0.04
        if best_score is None or score > best_score:
            best, best_score = x, score
    if best:
        return best
    if incumbent:
        current = next((x for x in items if x["name"] == incumbent), None)
        if current:
            return current
    return items[0] if items else None

def _pick_momentum(items, series_by_ticker, day):
    """Tematica con viento de cola: momentum 6 meses menos volatilidad."""
    best, best_score = None, None
    for x in items:
        s = series_by_ticker.get(x["ticker"])
        if not s: continue
        p_now = _price_at(s, day)
        p_6m = _price_at(s, day - dt.timedelta(days=182))
        if not p_now or not p_6m: continue
        mom = p_now/p_6m - 1
        pts = [p for d, p in s if day - dt.timedelta(days=182) <= d <= day]
        if len(pts) < 60: continue
        daily = [math.log(pts[i]/pts[i-1]) for i in range(1, len(pts))]
        vol = statistics.pstdev(daily) * math.sqrt(252)
        score = mom - 0.3 * vol
        if best_score is None or score > best_score:
            best, best_score = x, score
    return best or (items[0] if items else None)

def _pick_contrarian(items, series_by_ticker, day):
    """Tematica castigada en 12 meses pero con tendencia de 3 anos sana:
    comprar barato con catalizador de fondo, no perseguir momentum."""
    best, best_score = None, None
    for x in items:
        s = series_by_ticker.get(x["ticker"])
        if not s: continue
        p_now = _price_at(s, day)
        p_1y = _price_at(s, day - dt.timedelta(days=365))
        p_3y = _price_at(s, day - dt.timedelta(days=365*3))
        if not p_now or not p_1y or not p_3y: continue
        r1 = p_now/p_1y - 1
        ann3 = (p_now/p_3y) ** (1/3) - 1
        if ann3 <= 0: continue
        score = ann3 - r1
        if best_score is None or score > best_score:
            best, best_score = x, score
    return best or (items[0] if items else None)

SIMPLE_SLOTS = [
    ("nucleo_global_desarrollado", 0.60, "Bolsa mundial desarrollada: el motor"),
    ("rv_emergentes", 0.10, "Emergentes: China, India, Taiwán y demás"),
    ("oro_fisico", 0.20, "Oro físico: refugio cuando la bolsa cae"),
    ("cripto_bitcoin", 0.10, "Bitcoin: la parte pequeña y arriesgada"),
]
def model_portfolio(categories, series_by_ticker, macro=None, slots=None, fixed=False):
    today = max(d for s in series_by_ticker.values() for d, _ in s[-1:])
    # Revision 2027-01-01: el titular de cada hueco al cerrar el ano
    # anterior es el actual en la revision de enero (histeresis fiscal y
    # registro de rotacion). Solo desde 2027, para no reescribir el
    # historial ya publicado.
    history = []
    initial = None
    for y in range(today.year - 4, today.year):
        try:
            past = _model_year(categories, series_by_ticker, y, dt.date(y, 12, 31), macro, slots, fixed,
                               initial if y >= 2027 else None)
            initial = past.pop("_final_picks", None)
            history.append({"year": y, "return": past["return_ytd"],
                            "benchmark_return": past["benchmark_return_ytd"],
                            "vol": past["vol"], "benchmark_vol": past["benchmark_vol"], "maxdd": past["maxdd"], "benchmark_maxdd": past["benchmark_maxdd"], "contributions": past["contributions"], "_curve": past["curve"], "_bench_curve": past["benchmark_curve"]})
        except Exception:
            pass
# Metricas exigentes vs indice (peticion Borja 2026-12-17): CAGR,
    # drawdown maximo del periodo, Sharpe, Sortino y rolling 3 anos.
    # Historial disponible: desde 2022 (no hay 10 anos de esta regla).
    def chain(curves):
        out=[]; base=100.0
        for cur in curves:
            for d,v in cur:
                out.append((d, base*v/100))
            if cur: base=base*cur[-1][1]/100
        return out
    current = _model_year(categories, series_by_ticker, today.year, today, macro, slots, fixed,
                          initial if today.year >= 2027 else None)
    current.pop("_final_picks", None)
    all_curves=[h.pop("_curve") for h in history]+[current["curve"]]
    all_bench=[h.pop("_bench_curve") for h in history]+[current["benchmark_curve"]]
    def metrics_of(series):
        vals=[v for _,v in series]
        if len(vals)<50: return {}
        years=(dt.date.fromisoformat(series[-1][0])-dt.date.fromisoformat(series[0][0])).days/365.25
        cagr=(vals[-1]/100)**(1/years)-1 if years>0 else None
        peak=-1; maxdd=0
        for v in vals:
            peak=max(peak,v); maxdd=min(maxdd,v/peak-1)
        rets=[vals[i]/vals[i-1]-1 for i in range(1,len(vals))]
        # curva semanal: 52 periodos/ano aprox
        mean=sum(rets)/len(rets)
        sd=statistics.pstdev(rets) if len(rets)>1 else 0
        downside=math.sqrt(sum(min(r,0)**2 for r in rets)/len(rets)) if rets else 0
        sharpe=mean/sd*math.sqrt(52) if sd else None
        sortino=mean/downside*math.sqrt(52) if downside else None
        return {"cagr":cagr,"maxdd":maxdd,"sharpe":sharpe,"sortino":sortino,"years":years}
    port=chain(all_curves); bench=chain(all_bench)
    # rolling 3 anos: % de ventanas semanales donde cartera > indice
    def rolling(p,b,years=3):
        step=int(52*years); wins=tot=0
        bd=dict(b)
        for i in range(step,len(p)):
            d0,v0=p[i-step]; d1,v1=p[i]
            if d0 in bd and d1 in bd and bd[d0]:
                tot+=1
                if v1/v0>bd[d1]/bd[d0]: wins+=1
        return wins/tot if tot else None
    current["metrics"]={"portfolio":metrics_of(port),"benchmark":metrics_of(bench),
                        "rolling3_win":rolling(port,bench,3),"since_year":history[0]["year"] if history else today.year}
    current["history"]=history
    return current

def _model_year(categories, series_by_ticker, year, today, macro=None, slots=None, fixed=False, initial_picks=None):
    slots = slots or MODEL_SLOTS
    by_id = {c["id"]: c for c in categories}
    year_start = dt.date(year, 1, 1)
    quarters = [dt.date(year, m, 1) for m in (1, 4, 7, 10) if dt.date(year, m, 1) <= today]
    rotations, holdings_now = [], []
    contributions = {}
    # valor diario encadenado por trimestre
    value, bench_value = 100.0, 100.0
    curve, bench_curve = [], []
    bench_items = by_id.get("nucleo_global_desarrollado", {}).get("products", [])
    bench = next((x for x in bench_items if x["isin"] == "IE00BYX5NX33"), bench_items[0] if bench_items else None)  # Fidelity MSCI World en euros, referencia pedida por Borja
    prev_pick = dict(initial_picks or {})
    pick_since = {cid: f"{year}-01-01" for cid in prev_pick}
    for qi, qstart in enumerate(quarters):
        qend = quarters[qi+1] if qi+1 < len(quarters) else today + dt.timedelta(days=1)
        # Regimen macro mensual (backtest 2019-2026: revision mensual con
        # senales macro dio +12,6 % anual, vol 13,0 %, caida -27,8 %, frente
        # a +12,7 % / 14,0 % / -30,8 % revisando solo trimestral por tendencia).
        # Senales: indice bajo su media de 200 dias, VIX > 25 (miedo),
        # bono USA 10a +0,75 pp en 6 meses (tipos apretando), dolar +5 % en
        # 6 meses (liquidez retirandose). Con 1 o mas, defensiva: menos
        # nucleo, tecnologia fuera, mas oro y reparto con opciones.
        signals = []
        if bench:
            bs = series_by_ticker.get(bench["ticker"], [])
            past = [p for d, p in bs if d <= qstart][-200:]
            if len(past) >= 100 and past[-1] < sum(past)/len(past):
                signals.append("índice bajo su media de 200 días")
        if macro:
            vix = _price_at(macro.get("^VIX", []), qstart)
            if vix and vix > 25:
                signals.append(f"VIX en {vix:.0f} (miedo en el mercado)")
            tnx = _price_at(macro.get("^TNX", []), qstart)
            tnx6 = _price_at(macro.get("^TNX", []), qstart - dt.timedelta(days=182))
            if tnx and tnx6 and tnx - tnx6 > 0.75:
                signals.append("tipos USA subiendo fuerte en 6 meses")
            dxy = _price_at(macro.get("DX-Y.NYB", []), qstart)
            dxy6 = _price_at(macro.get("DX-Y.NYB", []), qstart - dt.timedelta(days=182))
            if dxy and dxy6 and dxy / dxy6 - 1 > 0.05:
                signals.append("dólar fortaleciéndose (liquidez más escasa)")
        regime = "defensivo" if signals else "alcista"
        weights = {cid: w for cid, w, role in slots}
        if regime == "defensivo" and not fixed:
            weights = {"nucleo_global_desarrollado": 0.35, "rv_emergentes": 0.05, "value_global": 0.15,
                       "tecnologia_global": 0.10, "oro_fisico": 0.25,
                       "cripto_bitcoin": 0.10}
        picks = []
        for cid, w0, role in slots:
            w = weights[cid]
            if cid == "satelite_contrario":
                items = []
                # Sin tecnologia_global: ya hay un hueco fijo de tecnologia y el
                # satelite no debe duplicar esa exposicion (paso en ene-2026).
                for tc in ["semiconductores","ia_robotica","ciberseguridad",
                           "biotecnologia","salud_global","defensa","energia_global",
                           "finanzas_global","industriales_global","consumo_global",
                           "utilities_global","inmobiliario_global"]:
                    for p in by_id.get(tc, {}).get("products", [])[:2]:
                        if p["ticker"] in {x[3]["ticker"] for x in picks}:
                            continue
                        q = dict(p); q["_cat"] = tc; items.append(q)
                pick = _pick_contrarian(items, series_by_ticker, qstart)
            elif cid == "tematica_momentum":
                items = []
                for tc in THEMATIC_CATS:
                    for p in by_id.get(tc, {}).get("products", [])[:2]:
                        q = dict(p); q["_cat"] = tc; items.append(q)
                pick = _pick_momentum(items, series_by_ticker, qstart)
            else:
                items = by_id.get(cid, {}).get("products", [])
                # Sin productos de reparto en la cartera modelo (van en la
                # cash flow): si hay alternativa de acumulacion, se excluyen.
                acc = [x for x in items if x.get("distribution") != "Reparto"]
                # Sin fondos con penalizacion por salir antes de tiempo ni
                # minimos altos: la cartera modelo debe poder rebalancear y
                # sacar capital sin castigo. Verificado en folleto:
                # Cobas (4% el primer ano, clases por antiguedad) y Azvalor
                # Internacional ES0112611001 (3% si sale antes de un ano y
                # minimo inicial de 5.000 euros).
                if cid == "calidad_empresarial":
                    # Calidad mundial, no solo EEUU (Borja, 2026-12-17):
                    # simulado mejor acumulado y menos concentracion USA.
                    acc = [x for x in acc if "USA" not in x.get("name","")]
                acc = [x for x in acc if "Cobas" not in x.get("name","")
                       and x.get("isin") != "ES0112611001"] or acc
                pick = _pick_at(acc or items, series_by_ticker, qstart, prev_pick.get(cid))
            if pick:
                picks.append((cid, w, role, pick))
                if prev_pick.get(cid) != pick["name"]:
                    pick_since[cid] = qstart.isoformat()
                if prev_pick.get(cid) and prev_pick[cid] != pick["name"]:
                    rotations.append({"date": qstart.isoformat(), "slot": role,
                                      "out": prev_pick[cid], "in": pick["name"]})
                prev_pick[cid] = pick["name"]
        if qi == len(quarters) - 1:
            holdings_now = [{"name": p["name"], "isin": p["isin"], "weight": w,
                             "role": role, "score": p["score"], "rank": p["rank"],
                             "cat": p.get("_cat", cid), "ticker": p["ticker"], "type": p.get("type"),
                             "availability": p.get("availability", "Sin confirmar"),
                             "ytd": p["metrics"].get("ytd"), "since": pick_since.get(cid)}
                            for cid, w, role, p in picks if w > 0]
        # dias del trimestre
        days = sorted({d for cid, w, role, p in picks
                       for d, _ in series_by_ticker.get(p["ticker"], [])
                       if qstart <= d < qend})
        base = {p["ticker"]: _price_at(series_by_ticker[p["ticker"]], qstart - dt.timedelta(days=1))
                for cid, w, role, p in picks}
        bench_base = _price_at(series_by_ticker[bench["ticker"]], qstart - dt.timedelta(days=1)) if bench else None
        v_start, b_start = value, bench_value
        # aportacion de cada hueco en el trimestre (puntos de rentabilidad)
        q_last = days[-1] if days else qstart
        for cid, w, role, p in picks:
            if base[p["ticker"]]:
                rel_p = _price_at(series_by_ticker[p["ticker"]], q_last) / base[p["ticker"]]
                # Aportacion por fondo, no por hueco: si el hueco rota, cada
                # fondo se queda solo con lo que aporto mientras estuvo.
                c = contributions.setdefault((role, p["name"]),
                        {"role": role, "weight": w, "points": 0.0, "funds": [p["name"]]})
                if w > 0:
                    c["weight"] = w
                c["points"] += w / (sum(x[1] for x in picks) or 1) * (rel_p - 1) * v_start
        for d in days:
            tot_w = sum(w for cid, w, role, p in picks if base[p["ticker"]]) or 1
            rel = sum(w / tot_w * (_price_at(series_by_ticker[p["ticker"]], d) / base[p["ticker"]])
                      for cid, w, role, p in picks if base[p["ticker"]])
            value = v_start * rel
            if bench and bench_base:
                bench_value = b_start * _price_at(series_by_ticker[bench["ticker"]], d) / bench_base
            curve.append([d.isoformat(), round(value, 2)])
            bench_curve.append([d.isoformat(), round(bench_value, 2)])
    vals = [v for _, v in curve]
    peak, maxdd = -1, 0
    for v in vals:
        peak = max(peak, v); maxdd = min(maxdd, v/peak - 1)
    daily = [math.log(vals[i]/vals[i-1]) for i in range(1, len(vals))] if len(vals) > 2 else []
    vol = statistics.pstdev(daily) * math.sqrt(252) if daily else None
    bvals = [v for _, v in bench_curve]
    bpeak, bmaxdd = -1, 0
    for v in bvals:
        bpeak = max(bpeak, v); bmaxdd = min(bmaxdd, v/bpeak - 1)
    bdaily = [math.log(bvals[i]/bvals[i-1]) for i in range(1, len(bvals))] if len(bvals) > 2 else []
    bvol = statistics.pstdev(bdaily) * math.sqrt(252) if bdaily else None
    # curva semanal para no engordar el fichero
    curve_w = curve[::5] + ([curve[-1]] if curve and curve[-1] not in curve[::5] else [])
    bench_w = bench_curve[::5] + ([bench_curve[-1]] if bench_curve and bench_curve[-1] not in bench_curve[::5] else [])
    return {"since": year_start.isoformat(), "holdings": holdings_now, "_final_picks": dict(prev_pick),
            "return_ytd": value/100 - 1, "vol": vol, "maxdd": maxdd,
            "benchmark_name": bench["name"] if bench else None,
            "benchmark_return_ytd": bench_value/100 - 1, "benchmark_vol": bvol,
            "benchmark_maxdd": bmaxdd, "curve": curve_w, "benchmark_curve": bench_w,
            "rotations": rotations, "contributions": sorted(contributions.values(), key=lambda x: -x["points"]),
            "regime": regime, "signals": signals, "rule": ("Pesos fijos: bolsa mundial desarrollada 60 %, emergentes 10 %, oro 20 % y bitcoin 10 %. Aportar en estos porcentajes y rebalancear una vez al año. Sin régimen macro ni rotaciones. Simulación, no recomendación." if fixed else "Revisión trimestral (1 ene, 1 abr, 1 jul, 1 oct): en cada hueco se queda el fondo de acumulación con mejor rentabilidad a 3 años ajustada por volatilidad, pero el actual solo sale si otro lo supera con claridad, porque vender ETFs tributa en España (sin traspaso gratuito como los fondos). Se rebalancea a los pesos objetivo. Sin ETFs de reparto: eso va en la cartera cash flow. Adaptación macro: si se activa alguna señal de riesgo (índice mundial bajo su media de 200 días, VIX por encima de 25, tipos de EE. UU. subiendo fuerte o dólar fortaleciéndose), la cartera se pone defensiva (núcleo 35 %, emergentes 5 %, value 15 %, oro 25 %, tecnología 10 %, bitcoin 10 %; tecnología siempre presente, también en defensivo); sin señales, ofensiva (núcleo 45 %, emergentes 5 %, value 15 %, oro 10 %, tecnología 15 %, bitcoin 10 %). Objetivo: superar al índice mundial controlando volatilidad y caída máxima.")}


# --- Cartera cash flow: reparto mensual simulado con 10.000 EUR ---
# Composicion aprobada por Borja el 2026-12-27 tras simulaciones de pesos:
# JEPQ 25 / WINC 30 / GLDI 20 / EUSD 25. WINC sustituye a JGPI/JEPG
# (mas sueldo mundial con opciones, menos estabilizador: vigilar erosion
# del precio en la revision mensual). GLDI minimo 20%: oro, unico
# diversificador que no es renta variable (criterio de Borja).
CASHFLOW_SLOTS = [
    ("JEPQ.L", "JPM Nasdaq Equity Premium Income UCITS (JEPQ)", 0.25),
    ("WINC.AS", "iShares World Equity High Income Active UCITS (WINC)", 0.30),
    ("YGLD.DE", "IncomeShares Gold+ Yield ETP (GLDI)", 0.20),
    ("EVSD.DE", "Global X European SuperDividend UCITS (EUSD)", 0.25),
]

def _eur_amount(raw, fx, day, amount):
    cur = raw["currency"]; scale = 0.01 if cur == "GBp" else 1.0
    if cur == "GBp": cur = "GBP"
    if cur == "EUR": return amount
    rates = fx.get(cur) or {}
    keys = sorted(rates); i = bisect.bisect_right(keys, day.isoformat()) - 1
    return amount * scale / rates[keys[i]] if i >= 0 else amount

def cashflow_portfolio(raw_by_symbol, fx, start=dt.date(2025, 1, 1), capital=10000.0):
    holdings, monthly, positions = [], {}, []
    total_div = 0.0; end_value = 0.0
    for ticker, name, w in CASHFLOW_SLOTS:
        raw = raw_by_symbol.get(ticker)
        if not raw: continue
        closes = [(dt.date.fromisoformat(d), p) for d, p in raw.get("close_series", [])]
        eur = {d: _eur_amount(raw, fx, d, p) for d, p in closes}
        buy_day = next((d for d, _ in closes if d >= start), None)
        if not buy_day: continue
        shares = capital * w / eur[buy_day]
        divs = []
        for d, a in raw.get("dividends", []):
            day = dt.date.fromisoformat(d)
            if day < buy_day: continue
            amt = _eur_amount(raw, fx, day, a) * shares
            if divs and abs((day - divs[-1][0]).days) <= 3 and abs(amt - divs[-1][1]) < 1e-6:
                continue  # duplicado de dividendo en dias consecutivos (Yahoo)
            divs.append((day, amt))
        for d, amt in divs:
            monthly.setdefault(d.strftime("%Y-%m"), 0.0)
            monthly[d.strftime("%Y-%m")] += amt
        h_div = sum(a for _, a in divs)
        positions.append({"shares": shares, "eur": eur, "buy_day": buy_day,
                          "weight": w, "divs": divs})
        last_day = closes[-1][0]; h_value = shares * eur[last_day]
        total_div += h_div; end_value += h_value
        meta = next((r for r in PRODUCTS if r[2] == ticker), None)
        holdings.append({"name": name, "ticker": ticker, "weight": w, "since": buy_day.isoformat(),
                         "isin": meta[3] if meta else "", "type": meta[5] if meta else "ETF",
                         "availability": AVAILABILITY.get(meta[3], "Sin confirmar") if meta else "Sin confirmar",
                         "cat": meta[0] if meta else "",
                         "dividends": round(h_div, 2), "dividends_year": round(sum(a for d, a in divs if d.year == dt.date.today().year), 2), "value": round(h_value, 2),
                         "price_return": h_value / (capital * w) - 1})
    months = []
    y, m = start.year, start.month
    today = dt.date.today()
    while (y, m) <= (today.year, today.month):
        key = f"{y:04d}-{m:02d}"
        months.append({"month": key, "dividends": round(monthly.get(key, 0.0), 2)})
        m += 1
        if m > 12: m = 1; y += 1
    # Ultimos 12 meses completos: el mes en curso (aun sin repartos el
    # dia 1) no debe bajar el sueldo medio ni la calculadora.
    completed = months[:-1] if months and months[-1]["month"] == today.strftime("%Y-%m") else months
    last12 = sum(x["dividends"] for x in completed[-12:])
    # Tabla anual: reparto neto, variacion del capital y rentabilidad total
    # del ano (capital final + reparto neto del ano, sobre capital inicial
    # del ano; repartos en efectivo sin reinvertir). Antes de que un ETF
    # empiece a cotizar (EUSD, sep-2025) su peso cuenta como efectivo.
    def capital_on(day):
        total = 0.0
        for pos in positions:
            if day < pos["buy_day"]:
                total += capital * pos["weight"]
            else:
                days = sorted(d for d in pos["eur"] if d <= day)
                total += pos["shares"] * pos["eur"][days[-1]] if days else capital * pos["weight"]
        return total
    years = []
    cap_start = capital
    for y in range(start.year, today.year + 1):
        cap_end = end_value if y == today.year else capital_on(dt.date(y, 12, 31))
        div_y = sum(a for pos in positions for d, a in pos["divs"] if d.year == y)
        net_y = div_y * 0.81
        years.append({"year": y, "dividends": round(div_y, 2),
                      "net_dividends": round(net_y, 2),
                      "capital_start": round(cap_start, 2),
                      "capital_end": round(cap_end, 2),
                      "capital_change": round(cap_end - cap_start, 2),
                      "capital_return": cap_end / cap_start - 1 if cap_start else 0,
                      "dividend_return": net_y / cap_start if cap_start else 0,
                      "total_return": (cap_end + net_y) / cap_start - 1 if cap_start else 0})
        cap_start = cap_end
    return {"capital": capital, "since": start.isoformat(), "holdings": holdings,
            "years": years,
            "months": months, "total_dividends": round(total_div, 2),
            "end_value": round(end_value, 2),
            "price_return": end_value / capital - 1,
            "total_return": (end_value + total_div) / capital - 1,
            "last12_dividends": round(last12, 2),
            "monthly_avg_last12": round(last12 / 12, 2),
            "yield_last12": last12 / capital}


def validate_payload(payload, old_total):
    """Blindaje: si los datos nuevos parecen rotos, no publicar nada.

    Devuelve lista de problemas; vacía = datos sanos. Al fallar, main()
    sale con error y GitHub Actions conserva la versión anterior en vivo.
    """
    problems = []
    total = sum(c["candidates"] for c in payload["categories"])
    universe = len({(p[0], p[2]) for p in PRODUCTS})
    if total < 0.85 * universe:
        problems.append(f"solo {total}/{universe} productos con datos (<85%)")
    if old_total and total < 0.90 * old_total:
        problems.append(f"productos {total} frente a {old_total} anteriores (<90%)")
    empty = [c["id"] for c in payload["categories"] if not c["candidates"]]
    sin_productos = [cid for cid in CATEGORIES if not any(p[0] == cid for p in PRODUCTS)]
    if sin_productos:
        problems.append(f"categorías definidas sin productos en el universo: {', '.join(sin_productos)}")
    if len(empty) > max(2, 0.05 * len(payload["categories"])):
        problems.append(f"{len(empty)} categorías vacías: {', '.join(empty[:8])}")
    if len(payload["errors"]) > 0.15 * universe:
        problems.append(f"{len(payload['errors'])} tickers con error (>15%)")
    # Invariantes que han fallado antes (Borja, 2026-12-16): pesos de la
    # cartera modelo suman 100%, calendario siempre 10 anos con huecos,
    # dividendos solo reparto con yield, sin ISIN con nombres distintos.
    mp = payload.get("model_portfolio") or {}
    wsum = sum(h.get("weight", 0) for h in mp.get("holdings", []))
    if mp and abs(wsum - 1) > 0.001:
        problems.append(f"pesos cartera modelo suman {wsum:.3f}, no 1")
    names_by_isin = {}
    for c in payload["categories"]:
        for p in c["products"]:
            cal = p["metrics"].get("calendar") or []
            if len(cal) != 10:
                problems.append(f"calendario {len(cal)} anos en {p['name']}")
                break
            names_by_isin.setdefault(p["isin"], set()).add(p["name"].replace(" (activo)", ""))
            if "dividend" in c["id"] and (p.get("distribution") != "Reparto" or not p["metrics"].get("div_yield")):
                problems.append(f"dividendo sin reparto/yield: {p['name']}")
    for isin, names in names_by_isin.items():
        if len(names) > 1:
            problems.append(f"ISIN {isin} con nombres distintos: {sorted(names)}")
        # Digito de control ISIN (Luhn sobre letras convertidas).
        digits = "".join(str(int(ch, 36)) for ch in isin)
        total_luhn = 0
        for i, ch in enumerate(reversed(digits)):
            d = int(ch)
            if i % 2 == 1:
                d *= 2
                if d > 9:
                    d -= 9
            total_luhn += d
        if len(isin) != 12 or total_luhn % 10:
            problems.append(f"ISIN con digito de control invalido: {isin}")
    for key in ("simple_portfolio", "cashflow_portfolio"):
        pf = payload.get(key) or {}
        ws = sum(h.get("weight", 0) for h in pf.get("holdings", []))
        if pf and abs(ws - 1) > 0.001:
            problems.append(f"pesos {key} suman {ws:.3f}, no 1")
    cf = payload.get("cashflow_portfolio") or {}
    if cf and not cf.get("years"):
        problems.append("cashflow sin tabla anual reparto/capital")
    for y in cf.get("years", []):
        if abs((y.get("dividend_return") or 0) + (y.get("capital_return") or 0)
               - (y.get("total_return") or 0)) > 0.001:
            problems.append(f"cashflow {y.get('year')}: reparto+capital no suma total")
    for c in payload["categories"]:
        for p in c["products"]:
            if not 0 <= (p.get("score") or -1) <= 100:
                problems.append(f"nota fuera de rango: {p['name']}")
            if p.get("distribution") != "Reparto" and p["metrics"].get("div_yield") is not None:
                problems.append(f"yield en producto de acumulacion: {p['name']}")
    return problems

def build_payload(previous=None):
    previous = previous or {}
    fx = {}
    for cur, sym in [("USD", "EURUSD=X"), ("GBP", "EURGBP=X"), ("CHF", "EURCHF=X")]:
        try:
            fx[cur] = fx_map(sym)
        except Exception as e:
            print(f"FX {cur} no disponible: {e}", file=sys.stderr)
    symbols = sorted({p[2] for p in PRODUCTS})
    raw_by_symbol, errors = {}, {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_chart, s): s for s in symbols}
        for fut in concurrent.futures.as_completed(futs):
            s = futs[fut]
            try:
                raw_by_symbol[s] = fut.result()
            except Exception as e:
                errors[s] = str(e)
    by_cat = {cid: [] for cid in CATEGORIES}
    series_by_ticker = {}
    seen_keys = set()
    products = []
    for row in PRODUCTS:
        keys = {(row[0], row[2]), (row[0], row[3])}
        if keys & seen_keys:
            print(f"DUPLICADO omitido: {row[0]} {row[1]} {row[2]} {row[3]}", file=sys.stderr)
            continue
        seen_keys |= keys
        products.append(row)
    for cat, name, ticker, isin, ter, typ, dist, quality in products:
        raw = raw_by_symbol.get(ticker)
        if not raw:
            continue
        try:
            series = to_eur(raw, fx)
            series_by_ticker[ticker] = clean_series(series)
            m = metrics(series); m["div_yield"] = raw.get("div_yield") if dist == "Reparto" else None
        except Exception as e:
            errors[ticker] = str(e)
            continue
        if m["history_years"] < 1:
            errors[ticker] = "historial inferior a 1 año, fuera del ranking"
            continue
        if (m.get("vol3") or 0) > 2.5 or abs(m.get("r1") or 0) > 8:
            errors[ticker] = "datos descartados por rentabilidad/volatilidad imposible"
            continue
        by_cat[cat].append({"name": name, "ticker": ticker, "isin": isin, "ter": ter,
                            "availability": AVAILABILITY.get(isin, "Sin confirmar"),
                            "duration": DURATION_BY_TICKER.get(ticker, DURATION_BY_CAT.get(cat)),
                            "type": typ, "distribution": dist, "quality": quality,
                            "currency": raw["currency"], "exchange": raw["exchange"],
                            "adjusted": raw["adjusted"], "metrics": m})
    macro_series = {}
    for sym in ("^VIX", "^TNX", "DX-Y.NYB"):
        try:
            macro_series[sym] = [(dt.date.fromisoformat(d), p) for d, p in fetch_chart(sym)["series"]]
        except Exception as e:
            print(f"Macro {sym} no disponible: {e}", file=sys.stderr)
    categories = []
    for cid, (group, title, desc) in CATEGORIES.items():
        items = score_category(by_cat[cid], cid) if by_cat[cid] else []
        for x in items:
            old_rank = previous.get((cid, x["ticker"]))
            x["rank_change"] = (old_rank - x["rank"]) if old_rank else None
        categories.append({"id": cid, "group": group, "title": title, "description": desc,
                           "candidates": len(items), "products": items,
                           "reserve": []})
    payload = {
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "methodology": {
            "score": "Fórmula por familia de activo (auditoría 2026-12-14): percentiles dentro de cada categoría; comisiones con más peso en indexados/materias/cripto, constancia y caída en gestión activa y mixtos, no perder en monetarios, reparto 36 en dividendos. Sin momento reciente.",
            "warning": "Radar informativo con un universo curado. No es una recomendación de inversión. Verifica disponibilidad, KID y comisiones en Trade Republic o MyInvestor antes de contratar.",
            "source": "Precios diarios públicos de Yahoo Finance convertidos a euros; comisiones revisadas manualmente en fichas públicas."
        },
        "errors": errors,
        "model_portfolio": model_portfolio(categories, series_by_ticker, macro_series),
        "cashflow_portfolio": cashflow_portfolio(raw_by_symbol, fx),
        "simple_portfolio": model_portfolio(categories, series_by_ticker, macro_series, SIMPLE_SLOTS, fixed=True),
        "categories": categories,
    }
    return payload

def main():
    previous = {}
    if OUT.exists():
        try:
            old = json.loads(OUT.read_text())
            for c in old.get("categories", []):
                for prod in c.get("products", []):
                    previous[(c["id"], prod["ticker"])] = prod.get("rank")
        except Exception:
            pass
    payload = build_payload(previous)
    old_total = 0
    if OUT.exists():
        try:
            old_total = sum(c.get("candidates", 0) for c in json.loads(OUT.read_text()).get("categories", []))
        except Exception:
            pass
    problems = validate_payload(payload, old_total)
    div_sin_yield = [p["name"] for c in payload["categories"] if c["id"].startswith("dividendos")
                     for p in c["products"] if p["metrics"].get("div_yield") is None]
    if len(div_sin_yield) > 3:
        problems.append(f"dividendos sin reparto calculado: {div_sin_yield[:5]}")
    if problems:
        print("DATOS RECHAZADOS, se conserva la versión anterior:", file=sys.stderr)
        for pr in problems:
            print(" -", pr, file=sys.stderr)
        sys.exit(1)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    ok = sum(c["candidates"] for c in payload["categories"])
    print(f"OK: {ok} productos puntuados en {len(payload['categories'])} categorías; {len(payload['errors'])} tickers con error")
    for sym, e in sorted(payload["errors"].items()):
        print("ERROR", sym, e)

if __name__ == "__main__":
    main()
