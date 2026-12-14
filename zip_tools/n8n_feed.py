"""Opt-in n8n feed cache for the Eugene alert checker and the daily report.

The BOT-N8N workflows "Eugene Alert Feeds Cache" and "Eugene Daily Report Feeds Cache" fetch the public source
feeds on a schedule and serve the last good copy of each (stale:true when the latest refresh failed).  This module
lets the existing code read from them WITHOUT changing how the data is parsed: intercept(url, params) returns an
object that has exactly the shape of the real upstream response (a parsed JSON object, or text) rebuilt from the
n8n copy, and the existing parser runs on it unchanged.  Whenever anything is off it returns None and the caller
makes the normal direct request, so a feed problem can never change a decision, only where the data came from:

  * n8n is not configured, unreachable, times out, or returns anything but HTTP 200   -> direct, for every source
  * the source is missing, has no data, is stale:true, or is older than the max age   -> direct, for that source
  * the n8n copy cannot reproduce the upstream response exactly (lossy fields)        -> direct, for that source

Opt-in: nothing happens unless EUGENE_N8N_BASE is set.  GitHub Actions never sets it (it cannot reach the LAN),
so the backup alert run is byte-for-byte what it was.
Environment (set in /etc/eugene-alerts/alerts.env on the VM):
  EUGENE_N8N_BASE         http://192.168.42.223:5678[,http://100.65.51.2:5678]   tried in order (LAN, then Tailscale)
  EUGENE_N8N_TOKEN_REF    op://vault/item/field   X-Bot-Token, read with the 1Password CLI at run time
  EUGENE_N8N_TOKEN        or the token itself (never commit it)
  EUGENE_N8N_TIMEOUT      seconds per request (default 10)
  EUGENE_N8N_MAX_AGE_S    max age of a cached source (default 900 s for alerts, 14400 s for the daily report)
  EUGENE_N8N_DISABLE=1    kill switch
Never prints or logs the token."""
import os, re, json, copy, html, threading, subprocess, datetime as dt
import urllib.request, urllib.error
from urllib.parse import urlsplit, parse_qsl, unquote
from zoneinfo import ZoneInfo

PT = ZoneInfo('America/Los_Angeles'); UTC = dt.timezone.utc
FEED_PATH = {'alerts': '/webhook/eugene-alert-feeds', 'daily': '/webhook/eugene-daily-feeds'}
_ORDER = {'alerts': ['alerts'], 'daily': ['daily', 'alerts']}   # the daily report may also use the alert feed's utility/tsunami sources
_DEFAULT_MAX_AGE = {'alerts': 900, 'daily': 14400}
_lock = threading.RLock()
_mode = None; _logger = None; _feeds = {}; _token = None; _used = {}; _fb = {}; _warned = set()

def _log(msg):
    try:
        if _logger: _logger(msg)
    except Exception: pass
def _warn(msg):
    if msg not in _warned: _warned.add(msg); _log(msg)

def configure(mode, logger=None, enabled=True):
    """mode = 'alerts' | 'daily'. Returns True when n8n is switched on for this process."""
    global _mode, _logger
    _logger = logger; _mode = None
    if not enabled or os.environ.get('EUGENE_N8N_DISABLE') == '1' or not _bases(): return False
    _mode = mode; return True

def active(): return _mode is not None
def _bases(): return [b.strip().rstrip('/') for b in os.environ.get('EUGENE_N8N_BASE', '').split(',') if b.strip()]
def _max_age(feed):
    try: return float(os.environ['EUGENE_N8N_MAX_AGE_S'])
    except Exception: return _DEFAULT_MAX_AGE[feed]

def _get_token():
    global _token
    if _token is not None: return _token or None
    t = (os.environ.get('EUGENE_N8N_TOKEN') or '').strip()
    if not t:
        ref = os.environ.get('EUGENE_N8N_TOKEN_REF')
        if ref:
            try:
                r = subprocess.run(['op', 'read', '--no-newline', ref], capture_output=True, text=True, timeout=30)
                if r.returncode == 0: t = r.stdout.strip()
                else: _warn(f'n8n: 1Password read of the feed token failed (exit {r.returncode})')
            except Exception as e: _warn(f'n8n: 1Password read of the feed token failed ({type(e).__name__})')
    _token = t or False
    return t or None

def _load(feed):
    """One request per feed per process. False when unavailable."""
    with _lock:
        if feed in _feeds: return _feeds[feed]
        res = False; tok = _get_token()
        if not tok: _warn('n8n: no feed token available - using direct fetches')
        else:
            try: T = float(os.environ.get('EUGENE_N8N_TIMEOUT', '10'))
            except Exception: T = 10.0
            errs = []
            for b in _bases():
                try:
                    req = urllib.request.Request(b + FEED_PATH[feed], headers={'X-Bot-Token': tok, 'Accept': 'application/json', 'User-Agent': 'eugene-sky n8n_feed'})
                    with urllib.request.urlopen(req, timeout=T) as r:
                        if r.status != 200: raise ValueError(f'HTTP {r.status}')
                        j = json.loads(r.read().decode('utf-8'))
                    if not isinstance(j, dict) or not isinstance(j.get('sources'), dict): raise ValueError('unexpected body')
                    res = j; break
                except urllib.error.HTTPError as e: errs.append(f'{b}: HTTP {e.code}')
                except Exception as e: errs.append(f'{b}: {type(e).__name__}')
            if not res: _warn(f'n8n: {feed} feed unavailable ({"; ".join(errs)}) - using direct fetches')
            else:
                pr = (res.get('summary') or {}).get('problems') or []
                if pr: _warn(f'n8n: {feed} feed reports stale sources: ' + ', '.join(str(x.get('source')) for x in pr))
        _feeds[feed] = res
        return res

def _age(e):
    try: return (dt.datetime.now(UTC) - dt.datetime.fromisoformat(str(e['fetched_at']).replace('Z', '+00:00'))).total_seconds()
    except Exception: return None

def _entry(name):
    first = None
    for feed in _ORDER[_mode]:
        j = _load(feed)
        if not j: first = first or f'{feed} feed unavailable'; continue
        e = (j.get('sources') or {}).get(name)
        if e is None: continue
        if e.get('stale'): why = 'stale:true' + (f" ({str(e.get('error') or '')[:70]})" if e.get('error') else '')
        elif e.get('data') is None: why = 'no data'
        else:
            a = _age(e)
            if a is None: why = 'no fetched_at'
            elif a > _max_age(feed): why = f'too old ({int(a)} s)'
            else: return e, None
        first = first or why
    return None, first or 'source not in feed'

def _src(*names):
    """First usable cached source among the candidate names -> (name, entry), else None (and the reason is recorded)."""
    why = None
    for nm in names:
        e, w = _entry(nm)
        if e is not None: return nm, e
        why = why or (nm, w)
    nm, w = why or (names[0], 'not available'); _fb[nm] = w
    return None

def _done(nm, out, why='n8n copy cannot reproduce the upstream response exactly'):
    if out is None: _fb[nm] = why; _used.pop(nm, None); return None
    _used[nm] = 1; _fb.pop(nm, None); return out

def summary():
    """-> (used source names, {source: reason it fell back to a direct fetch})"""
    return sorted(_used), dict(_fb)
def summary_text():
    u, f = summary()
    return f"n8n used {len(u)} source(s)" + (f" [{','.join(u)}]" if u else '') + (f"; direct fallback {len(f)} [{'; '.join(f'{k}: {v}' for k, v in sorted(f.items()))}]" if f else '')

class Resp:
    """Minimal stand-in for requests.Response."""
    status_code = 200
    def __init__(self, obj): self._o = obj
    def json(self): return copy.deepcopy(self._o)
    @property
    def text(self): return self._o if isinstance(self._o, str) else json.dumps(self._o)
    def raise_for_status(self): return None

def _today(): return dt.datetime.now(PT).date().isoformat()
def _split(url, params):
    u = urlsplit(url); q = dict(parse_qsl(u.query, keep_blank_values=True))
    for k, v in (params or {}).items(): q[k] = str(v)
    return f'{u.scheme}://{u.netloc}{u.path}'.lower(), q, unquote(u.path)

# ---------------------------------------------------------------- converters (n8n copy -> upstream-shaped response)
def _usgs(m, q, p):
    nm = 'usgs_' + m.group(1).replace('.', '_'); r = _src(nm)
    if not r: return None
    d = r[1]['data']; qs = d.get('quakes')
    if not isinstance(qs, list) or d.get('count') != len(qs): return _done(nm, None)
    feats = [{'id': x.get('id'), 'properties': {'mag': x.get('mag'), 'place': x.get('place'), 'time': x.get('time'), 'tsunami': x.get('tsunami'),
             'url': x.get('url'), 'felt': x.get('felt'), 'status': x.get('status')},
             'geometry': {'coordinates': [x.get('lon'), x.get('lat'), x.get('depth')]}} for x in qs]
    return _done(nm, {'features': feats})

def _nws(m, q, p):
    if q == {'area': 'OR'}: names = ('nws_area_or',)
    elif q == {'point': '44.052,-123.087'}: names = ('nws_point',)
    elif q == {'zone': 'ORZ118,ORC039'}: names = ('nws_alerts_zone', 'nws_zone') if _mode == 'daily' else ('nws_zone',)
    else: return None
    r = _src(*names)
    if not r: return None
    nm, e = r; al = e['data'].get('alerts')
    if not isinstance(al, list) or e['data'].get('count') != len(al): return _done(nm, None)
    feats = [{'properties': {'id': a.get('id'), 'event': a.get('event'), 'headline': a.get('headline'), 'areaDesc': a.get('areaDesc'), 'severity': a.get('severity'),
              'sent': a.get('sent'), 'ends': a.get('ends'), 'expires': a.get('expires'), 'messageType': a.get('messageType'), 'status': a.get('status'),
              'references': [{'identifier': x} for x in (a.get('references') or [])], 'description': a.get('description') or '',
              'geocode': {'SAME': a.get('same') or []}}} for a in al]
    return _done(nm, {'features': feats})

def _nws_forecast(m, q, p):
    r = _src('nws_forecast')
    if not r: return None
    per = r[1]['data'].get('periods')
    if not isinstance(per, list) or not per: return _done('nws_forecast', None)
    out = []
    for x in per:
        y = dict(x); pop = y.pop('probabilityOfPrecipitation', None); y['probabilityOfPrecipitation'] = {'unitCode': 'wmoUnit:percent', 'value': pop}; out.append(y)
    return _done('nws_forecast', {'properties': {'periods': out}})

_OM = {'latitude': '44.05', 'longitude': '-123.09', 'daily': 'temperature_2m_max,temperature_2m_min,precipitation_sum,snowfall_sum,precipitation_probability_max',
       'temperature_unit': 'fahrenheit', 'precipitation_unit': 'inch', 'timezone': 'America/Los_Angeles', 'forecast_days': '7'}
def _open_meteo(m, q, p):
    if q != _OM: return None
    r = _src('open_meteo_forecast')
    if not r: return None
    dly = r[1]['data'].get('daily')
    if not isinstance(dly, dict) or not dly.get('time') or dly['time'][0] != _today(): return _done('open_meteo_forecast', None, "forecast does not start today")
    return _done('open_meteo_forecast', {'daily': dly})

_AQ = {'latitude': '44.05', 'longitude': '-123.09', 'hourly': 'us_aqi,pm2_5', 'timezone': 'America/Los_Angeles', 'forecast_days': '2'}
def _air(m, q, p):
    if q != _AQ: return None
    r = _src('air_quality')
    if not r: return None
    h = r[1]['data'].get('hourly')
    if not isinstance(h, dict) or not h.get('time') or len(h['time']) < 48 or not str(h['time'][0]).startswith(_today()): return _done('air_quality', None, 'hourly data does not start today')
    return _done('air_quality', {'hourly': {k: (v[:48] if isinstance(v, list) else v) for k, v in h.items()}})   # the direct request asks for 2 days = 48 hours

def _nwps(m, q, p):
    nm = 'nwps_' + m.group(1).lower(); r = _src(nm)
    if not r: return None
    d = r[1]['data']
    return _done(nm, {'status': d['status']} if d.get('status') is not None else {})

def _swpc(m, q, p):
    r = _src('swpc_3day_forecast')
    if not r: return None
    t = r[1]['data'].get('text')
    return _done('swpc_3day_forecast', t if isinstance(t, str) and 200 < len(t) < 5900 else None, 'text may be truncated in the n8n copy')

_TIDE = {'product': 'predictions', 'interval': 'hilo', 'station': '9435380', 'range': '24', 'datum': 'MLLW', 'units': 'english', 'time_zone': 'lst_ldt', 'format': 'json'}
def _tides(m, q, p):
    q = dict(q); q.pop('application', None); b = q.pop('begin_date', '')
    if q != _TIDE or not re.fullmatch(r'\d{8}', b): return None
    r = _src('noaa_tides_9435380')
    if not r: return None
    pr = r[1]['data'].get('predictions'); day = f'{b[:4]}-{b[4:6]}-{b[6:]}'
    if not isinstance(pr, list) or day not in {str(x.get('t', ''))[:10] for x in pr}: return _done('noaa_tides_9435380', None, 'requested day is not in the cached window')
    return _done('noaa_tides_9435380', {'predictions': [x for x in pr if str(x.get('t', '')).startswith(day)]})

def _nifc(m, q, p):
    if not (q.get('where') == "IncidentTypeCategory='WF'" and q.get('geometry') == '-123.09,44.05' and q.get('distance') == '100'
            and q.get('outFields') == 'IncidentName,IncidentSize,PercentContained' and q.get('f') == 'json'): return None
    r = _src('nifc_wildfires_100mi')
    if not r: return None
    d = r[1]['data']; fires = d.get('fires')
    if not isinstance(fires, list) or d.get('count') != len(fires): return _done('nifc_wildfires_100mi', None)
    wf = [x for x in fires if x.get('IncidentTypeCategory') == 'WF']
    sizes = [x.get('IncidentSize') or 0 for x in wf]
    if len(set(sizes)) != len(sizes): return _done('nifc_wildfires_100mi', None, 'tied fire sizes (list order would differ from the direct query)')
    return _done('nifc_wildfires_100mi', {'features': [{'attributes': {k: x.get(k) for k in ('IncidentName', 'IncidentSize', 'PercentContained')}} for x in wf]})

def _yahoo(m, q, p):
    if q != {'range': '5d', 'interval': '1d'}: return None
    sym = p.split('/chart/', 1)[1]; nm = 'yahoo_' + re.sub(r'[^a-z0-9]+', '_', sym.lower()).strip('_'); r = _src(nm)
    if not r: return None
    c = r[1]['data'].get('closes')
    if not isinstance(c, list) or r[1]['data'].get('symbol') != sym: return _done(nm, None)
    return _done(nm, {'chart': {'result': [{'indicators': {'quote': [{'close': c}]}}]}})

def _gn_quakes(m, q, p):
    if q != {'MMI': '3'}: return None
    r = _src('geonet_quakes_mmi3')
    if not r: return None
    d = r[1]['data']; qs = d.get('quakes')
    if not isinstance(qs, list) or d.get('count') != len(qs): return _done('geonet_quakes_mmi3', None)
    return _done('geonet_quakes_mmi3', {'features': [{'properties': {k: x.get(k) for k in ('publicID', 'time', 'magnitude', 'depth', 'mmi', 'locality', 'quality')},
                                                      'geometry': {'coordinates': [x.get('lon'), x.get('lat')]}} for x in qs]})
def _gn_val(m, q, p):
    if q: return None
    r = _src('geonet_volcano_val')
    if not r: return None
    d = r[1]['data']; vs = d.get('volcanoes')
    if not isinstance(vs, list) or d.get('count') != len(vs): return _done('geonet_volcano_val', None)
    return _done('geonet_volcano_val', {'features': [{'properties': {k: x.get(k) for k in ('volcanoID', 'volcanoTitle', 'level', 'acc', 'activity', 'hazards')},
                                                      'geometry': {'coordinates': [x.get('lon'), x.get('lat')]}} for x in vs]})
def _gn_news(m, q, p):
    if q: return None
    r = _src('geonet_news')
    if not r: return None
    it = r[1]['data'].get('items')
    if not isinstance(it, list) or any(len(str(x.get('title') or '')) >= 300 for x in it): return _done('geonet_news', None)
    return _done('geonet_news', {'feed': it})
def _hans(m, q, p):
    r = _src('usgs_hans_elevated')
    if not r: return None
    d = r[1]['data']; vs = d.get('volcanoes')
    if not isinstance(vs, list) or d.get('count') != len(vs) or any(isinstance(v, str) and len(v) >= 400 for o in vs for v in o.values()): return _done('usgs_hans_elevated', None, 'list may be truncated in the n8n copy')
    return _done('usgs_hans_elevated', vs)
def _jma_list(m, q, p):
    r = _src('jma_volcano_list')
    if not r: return None
    d = r[1]['data']; vs = d.get('volcanoes')
    if not isinstance(vs, list) or d.get('count') != len(vs): return _done('jma_volcano_list', None)
    return _done('jma_volcano_list', vs)
def _jma_warn(m, q, p):
    r = _src('jma_volcano_warning')
    if not r: return None
    d = r[1]['data']; ws = d.get('warnings')
    if not isinstance(ws, list) or d.get('count') != len(ws): return _done('jma_volcano_warning', None, 'warnings list may be truncated in the n8n copy')
    return _done('jma_volcano_warning', ws)

def _pac_list(m, q, p):
    r = _src('pacific_power_list')
    if not r: return None
    d = r[1]['data']
    return _done('pacific_power_list', {k: d.get(k) for k in ('count', 'totalState', 'last_upd', 'zips', 'counties') if k in d})
def _pac_map(m, q, p):
    r = _src('pacific_power')
    if not r: return None
    d = r[1]['data']; o = d.get('outages')
    if not isinstance(o, list) or d.get('outages_total') != len(o): return _done('pacific_power', None)
    keep = ('latitude', 'longitude', 'custOut', 'zip', 'cause', 'etr', 'reported', 'crewStatus', 'outCount')
    out = {k: d[k] for k in ('count', 'totalState', 'last_upd') if k in d}; out['outages'] = [{k: x[k] for k in keep if k in x} for x in o]
    return _done('pacific_power', out)
_EWEB_F = {'OBJECTID', 'incidentid', 'custcnt', 'ostart', 'etor', 'name', 'cause', 'status'}
def _eweb(m, q, p):
    req = [x for x in (q.get('outFields') or '').split(',') if x]
    if not (q.get('where') == '1=1' and q.get('returnGeometry') == 'false' and q.get('f') == 'json' and req and set(req) <= _EWEB_F): return None
    r = _src('eweb_outages')
    if not r: return None
    o = r[1]['data'].get('outages')
    if not isinstance(o, list): return _done('eweb_outages', None)
    return _done('eweb_outages', {'features': [{'attributes': {k: a.get(k) for k in req}} for a in o]})
def _nisc(m, q, p):
    if q: return None
    nm = {'epud': 'emerald_pud', 'blachlylane': 'blachly_lane'}[m.group(1)]; r = _src(nm)
    if not r: return None
    d = r[1]['data']
    if not isinstance(d.get('outages'), list) or not isinstance(d.get('region_datasets'), list): return _done(nm, None)
    return _done(nm, {'totalServed': d.get('totalServed'), 'lastUpdate': d.get('lastUpdate'),
                      'outages': [{k: x[k] for k in ('id', 'nbrOut', 'planned', 'timeOff') if k in x} for x in d['outages']],
                      'regionDataSets': [{'id': s.get('id'), 'description': s.get('description'), 'regions': s.get('regions') or []} for s in d['region_datasets']]})
def _bpa_wind(m, q, p):
    r = _src('bpa_wind_baltwg')
    if not r: return None
    ln = r[1]['data'].get('latest_lines')
    ok = isinstance(ln, list) and any(x[:2].isdigit() and len(x.split('\t')) >= 6 and x.split('\t')[1].strip() for x in ln)   # same row filter power_feeds.bpa_grid uses
    return _done('bpa_wind_baltwg', '\n'.join(ln) if ok else None, 'no populated data row in the cached tail of the file')

def _esc(s): return html.escape(str(s), quote=True)
def _tsunami(m, q, p):
    nm = {'phebatom': 'tsunami_phe', 'paaqatom': 'tsunami_paa'}[m.group(1)]; r = _src(nm)
    if not r: return None
    d = r[1]['data']; en = d.get('entries')
    if not isinstance(en, list) or d.get('entry_count') != len(en) or len(en) >= 25 or any(len(x.get('summary') or '') >= 700 or not x.get('link') for x in en): return _done(nm, None, 'entry list may be truncated in the n8n copy')
    xml = '<feed>' + ''.join('<entry><title>' + _esc(x.get('title') or '') + '</title><updated>' + _esc(x.get('updated') or '') + '</updated><summary><div>' + _esc(x.get('summary') or '') + '</div></summary>'
                              '<link href="' + _esc(x['link']) + '"/>' + (f"<geo:lat>{x['lat']}</geo:lat>" if x.get('lat') is not None else '') +
                              (f"<geo:long>{x['long']}</geo:long>" if x.get('long') is not None else '') + '</entry>' for x in en) + '</feed>'
    return _done(nm, xml)

# Not routed on purpose (the n8n copy drops fields the report needs, so these always stay direct): TripCheck incidents / road weather
# (no coordinates on incidents, no end-location on reports), ESPN schedules (no timeValid), the MLB schedule (no home-team id / TBD flag),
# PHIVOLCS, MAGMA and BPA TODAY.HTM (HTML re-written by n8n).
def _lit(u): return '^' + re.escape(u.lower()) + '$'
_ROUTES = [
    (r'^https://earthquake\.usgs\.gov/earthquakes/feed/v1\.0/summary/(2\.5_day|4\.5_day)\.geojson$', _usgs),
    (_lit('https://api.weather.gov/alerts/active'), _nws),
    (_lit('https://api.weather.gov/gridpoints/PQR/85,39/forecast'), _nws_forecast),
    (_lit('https://api.open-meteo.com/v1/forecast'), _open_meteo),
    (_lit('https://air-quality-api.open-meteo.com/v1/air-quality'), _air),
    (r'^https://api\.water\.noaa\.gov/nwps/v1/gauges/(haro3|vido3)$', _nwps),
    (_lit('https://services.swpc.noaa.gov/text/3-day-forecast.txt'), _swpc),
    (_lit('https://api.tidesandcurrents.noaa.gov/api/prod/datagetter'), _tides),
    (_lit('https://services3.arcgis.com/T4QMspbfLg3qTGWY/arcgis/rest/services/WFIGS_Incident_Locations_Current/FeatureServer/0/query'), _nifc),
    (r'^https://query1\.finance\.yahoo\.com/v8/finance/chart/(.+)$', _yahoo),
    (_lit('https://api.geonet.org.nz/quake'), _gn_quakes),
    (_lit('https://api.geonet.org.nz/volcano/val'), _gn_val),
    (_lit('https://api.geonet.org.nz/news/geonet'), _gn_news),
    (_lit('https://volcanoes.usgs.gov/hans-public/api/volcano/getElevatedVolcanoes'), _hans),
    (_lit('https://www.jma.go.jp/bosai/volcano/const/volcano_list.json'), _jma_list),
    (_lit('https://www.jma.go.jp/bosai/volcano/data/warning.json'), _jma_warn),
    (_lit('https://www.pacificpower.net/etc/pcorp/datafiles/outagemap/listOR.json'), _pac_list),
    (_lit('https://www.pacificpower.net/etc/pcorp/datafiles/outagemap/mapOR.json'), _pac_map),
    (_lit('https://services7.arcgis.com/6AM8yPAeyXiPc9eF/arcgis/rest/services/PublicOutageMap_Public_View/FeatureServer/0/query'), _eweb),
    (r'^https://outagemap-data\.cloud\.coop/(epud|blachlylane)/hosted_outage_map/summary\.json$', _nisc),
    (_lit('https://transmission.bpa.gov/business/operations/Wind/baltwg.txt'), _bpa_wind),
    (r'^https://www\.tsunami\.gov/events/xml/(phebatom|paaqatom)\.xml$', _tsunami),
]
_ROUTES = [(re.compile(rx), fn) for rx, fn in _ROUTES]

def intercept(url, params=None):
    """Rebuilt upstream response (parsed JSON object or text) from the n8n cache, or None -> caller fetches directly. Never raises."""
    if _mode is None: return None
    try:
        base, q, path = _split(url, params)
        for rx, fn in _ROUTES:
            mm = rx.match(base)
            if mm:
                out = fn(mm, q, path)
                return copy.deepcopy(out) if out is not None else None
        return None
    except Exception as e:
        _warn(f'n8n: adapter error ({type(e).__name__}) - using direct fetch'); return None
