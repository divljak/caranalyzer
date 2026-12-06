"""Structured engine / power / fuel / gearbox fields from an ad title and, when we have it, the
ad page's own labels (Kubikaža, Snaga motora (KW), Gorivo, Transmisija).

Pure functions: no network, no database. A value is only filled when the text states it; nothing
is guessed from the model name (a BMW "320d" says diesel, but not its displacement).
Detail-page labels win over the title; the title only adds what the labels do not have
(engine family such as TDI, or DSG).
"""
import re

# Engine families, longest/most specific first. Value = (display token, implied fuel or None).
FAMILIES = [
    (r'blue\s*hdi', 'BlueHDi', 'diesel'),
    (r'e[\s-]?hdi', 'e-HDi', 'diesel'),
    (r'hdi', 'HDi', 'diesel'),
    (r'tdci', 'TDCi', 'diesel'),
    (r'tdi', 'TDI', 'diesel'),
    (r'tfsi', 'TFSI', 'petrol'),
    (r'tsi', 'TSI', 'petrol'),
    (r'cdti', 'CDTI', 'diesel'),
    (r'cdi', 'CDI', 'diesel'),
    (r'crdi', 'CRDi', 'diesel'),
    (r'dci', 'dCi', 'diesel'),
    (r'jtdm?', 'JTD', 'diesel'),
    (r'multi\s*jet', 'MultiJet', 'diesel'),
    (r't[\s-]?gdi', 'T-GDI', 'petrol'),
    (r'gdi', 'GDI', 'petrol'),
    (r'eco\s*boost', 'EcoBoost', 'petrol'),
    (r'pure\s*tech', 'PureTech', 'petrol'),
    (r'tce', 'TCe', 'petrol'),
    (r'skyactiv[\s-]?d', 'Skyactiv-D', 'diesel'),
    (r'skyactiv[\s-]?g', 'Skyactiv-G', 'petrol'),
    (r'vtec', 'VTEC', 'petrol'),
    (r'd4d', 'D-4D', 'diesel'),
]
FAMILY_RE = [(re.compile(r'(?<![a-z0-9])' + pattern + r'(?![a-z0-9])', re.I), token, implied)
             for pattern, token, implied in FAMILIES]
# Displacement written as 1.6 / 1,6 / 2.0 next to the engine, never inside a longer number.
LITERS_RE = re.compile(r'(?<![\d.,])([0-6])[.,](\d)(?![\d.,])')
KW_RE = re.compile(r'(?<!\d)(\d{2,3})\s*kw\b', re.I)
HP_RE = re.compile(r'(?<!\d)(\d{2,3})\s*(?:ks|hp|ps|konja|kc)\b', re.I)
# BMW style "320d" / "520 d" / "x3 20d": a diesel suffix right after the model number.
BMW_DIESEL_RE = re.compile(r'(?<![a-z0-9])(?:[1-8]\d{2}|x[1-7]\s*\d{2})\s?d(?![a-z0-9])', re.I)

AUTOMATIC_RE = re.compile(r'(?<![a-z])(dsg|s[\s-]?tronic|tiptronic|steptronic|multitronic|powershift|'
                          r'edc|eat[68]|cvt|automatik\w*|automat|automatic|aut\.)(?![a-z])', re.I)
MANUAL_RE = re.compile(r'(?<![a-z])(manuel\w*|manual\w*|ručni|rucni|mjenjač\s+manual|6\s*brzina)(?![a-z])', re.I)
GEARBOX_DETAIL = {'dsg': 'DSG', 's tronic': 'S tronic', 's-tronic': 'S tronic', 'stronic': 'S tronic',
                  'tiptronic': 'Tiptronic', 'steptronic': 'Steptronic', 'multitronic': 'Multitronic',
                  'powershift': 'PowerShift', 'edc': 'EDC', 'eat6': 'EAT6', 'eat8': 'EAT8', 'cvt': 'CVT'}

FUEL_WORDS = [
    (re.compile(r'(?<![a-z])(plug[\s-]?in|phev|hibrid\w*|hybrid\w*)(?![a-z])', re.I), 'hybrid'),
    (re.compile(r'(?<![a-z])(elektri\w*|electric|ev)(?![a-z])', re.I), 'electric'),
    (re.compile(r'(?<![a-z])(dizel|diesel)(?![a-z])', re.I), 'diesel'),
    (re.compile(r'(?<![a-z])(benzin\w*|petrol)(?![a-z])', re.I), 'petrol'),
    (re.compile(r'(?<![a-z])(lpg|plin|cng)(?![a-z])', re.I), 'gas'),
]

FUEL_LABELS = {'dizel': 'diesel', 'diesel': 'diesel', 'benzin': 'petrol', 'petrol': 'petrol',
               'hibrid': 'hybrid', 'hybrid': 'hybrid', 'elektro': 'electric', 'električni': 'electric',
               'electric': 'electric', 'plin': 'gas', 'benzin + plin': 'gas', 'lpg': 'gas', 'cng': 'gas'}
FUEL_SHORT = {'diesel': 'dizel', 'petrol': 'benzin', 'hybrid': 'hibrid', 'electric': 'elektro', 'gas': 'plin'}

KW_TO_HP = 1.35962


def _liters_from_label(value):
    """'1.6', '2,0', '1598' (ccm) or '1598 ccm' -> 1.6 / 2.0; anything else -> None."""
    text = (value or '').strip().lower().replace('ccm', '').replace('cm3', '').strip()
    match = re.fullmatch(r'(\d+)(?:[.,](\d+))?', text)
    if not match:
        return None
    number = float(match.group(1) + ('.' + match.group(2) if match.group(2) else ''))
    if number >= 500:  # cubic centimetres
        number = number / 1000
    liters = round(number, 1)
    return liters if 0.6 <= liters <= 7.0 else None


def _int_label(value, low, high):
    match = re.fullmatch(r'\s*(\d{2,4})\s*(?:kw)?\s*', value or '', re.I)
    if not match:
        return None
    number = int(match.group(1))
    return number if low <= number <= high else None


def _fuel_label(value):
    return FUEL_LABELS.get(' '.join((value or '').casefold().split()))


def _gearbox_label(value):
    value = (value or '').casefold().strip()
    if value in {'automatik', 'automatski', 'automatic', 'poluautomatik', 'poluautomatski'}:
        return 'automatic'
    if value in {'manuelni', 'manualni', 'manual', 'ručni'}:
        return 'manual'
    return None


def title_specs(title):
    """Whatever the title states; every field may be None."""
    title = ' '.join((title or '').split())
    family = implied = None
    for pattern, token, fuel in FAMILY_RE:
        if pattern.search(title):
            family, implied = token, fuel
            break
    liters = None
    for match in LITERS_RE.finditer(title):
        value = float(match.group(1) + '.' + match.group(2))
        if 0.8 <= value <= 6.5:
            liters = value
            break
    kw = next((int(m.group(1)) for m in KW_RE.finditer(title) if 30 <= int(m.group(1)) <= 600), None)
    hp = next((int(m.group(1)) for m in HP_RE.finditer(title) if 40 <= int(m.group(1)) <= 800), None)
    fuel = next((value for pattern, value in FUEL_WORDS if pattern.search(title)), None)
    if fuel is None and implied:
        fuel = implied
    if fuel is None and BMW_DIESEL_RE.search(title):
        fuel = 'diesel'
    gearbox = gearbox_detail = None
    automatic = AUTOMATIC_RE.search(title)
    if automatic:
        gearbox = 'automatic'
        gearbox_detail = GEARBOX_DETAIL.get(automatic.group(1).casefold().replace('  ', ' '))
    elif MANUAL_RE.search(title):
        gearbox = 'manual'
    return {'engine_liters': liters, 'engine_family': family, 'power_kw': kw, 'power_hp': hp,
            'fuel': fuel, 'gearbox': gearbox, 'gearbox_detail': gearbox_detail}


def engine_token(liters, family, fuel):
    """Grouping token: '2.0 TDI', '1.6 dizel', 'TDI' or None when the ad says nothing useful."""
    if liters is not None and family:
        return f'{liters:.1f} {family}'
    if liters is not None:
        return f'{liters:.1f} {FUEL_SHORT[fuel]}' if fuel in FUEL_SHORT else f'{liters:.1f}'
    return family or None


def parse_specs(title, attributes=None):
    """Merge ad-page labels (preferred) with the title. Returns plain fields plus `source`."""
    attributes = attributes or {}
    from_title = title_specs(title)
    liters = _liters_from_label(attributes.get('Kubikaža'))
    kw = _int_label(attributes.get('Snaga motora (KW)'), 30, 600)
    fuel = _fuel_label(attributes.get('Gorivo'))
    gearbox = _gearbox_label(attributes.get('Transmisija'))
    used_labels = any(v is not None for v in (liters, kw, fuel, gearbox))
    result = {
        'engine_liters': liters if liters is not None else from_title['engine_liters'],
        'engine_family': from_title['engine_family'],
        'power_kw': kw if kw is not None else from_title['power_kw'],
        'fuel': fuel or from_title['fuel'],
        'gearbox': gearbox or from_title['gearbox'],
        'gearbox_detail': from_title['gearbox_detail'],
    }
    # A title family that contradicts the ad's own fuel label (TDI on a petrol ad) is dropped.
    implied = next((f for _, token, f in FAMILY_RE if token == result['engine_family']), None)
    if fuel and implied and implied != fuel and fuel != 'hybrid':
        result['engine_family'] = None
    if result['gearbox'] == 'manual':
        result['gearbox_detail'] = None
    hp = from_title['power_hp']
    if result['power_kw'] is None and hp is not None:
        result['power_kw'] = round(hp / KW_TO_HP)
    result['power_hp'] = round(result['power_kw'] * KW_TO_HP) if result['power_kw'] is not None else None
    result['engine_token'] = engine_token(result['engine_liters'], result['engine_family'], result['fuel'])
    has_title = any(from_title[k] is not None for k in from_title)
    result['source'] = ('detail+title' if used_labels and has_title else 'detail' if used_labels
                        else 'title' if has_title else None)
    return result
