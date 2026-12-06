#!/usr/bin/env python3
"""Maintain config/tracked_models.json. Never visits OLX.

  derive --snapshot FILE.json.gz   rank make+model families in a canonical/Supabase snapshot
  derive --database-url-env VAR    same, from a READ-ONLY database URL held in env var VAR
  todo                             models whose OLX search filter is not filled in yet
  set KEY 'https://olx.ba/pretraga?...'
                                   copy the brand/model filter from an OLX search URL you opened
                                   in a browser (pick the make and model on olx.ba, copy the URL)

`derive` prints counts only (no ad content). Mercedes and BMW ads use per-engine model labels
("C 220", "320d"); they are merged into families (C-Klasa, Serija 3) before ranking.
"""
import argparse
from collections import Counter
import gzip
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from database.market_panel import DEFAULT_CONFIG, RESERVED_PARAMS, ConfigError, load_config, parse_config

FAMILY_RULES = [
    ('Mercedes-Benz', re.compile(r'^C\s?\d{3}', re.I), 'C-Klasa'),
    ('Mercedes-Benz', re.compile(r'^E\s?\d{3}', re.I), 'E-Klasa'),
    ('Mercedes-Benz', re.compile(r'^A\s?\d{3}', re.I), 'A-Klasa'),
    ('Mercedes-Benz', re.compile(r'^B\s?\d{3}', re.I), 'B-Klasa'),
    ('Mercedes-Benz', re.compile(r'^S\s?\d{3}', re.I), 'S-Klasa'),
    ('BMW', re.compile(r'^1\d{2}[a-z]?$', re.I), 'Serija 1'),
    ('BMW', re.compile(r'^3\d{2}[a-z]?$', re.I), 'Serija 3'),
    ('BMW', re.compile(r'^5\d{2}[a-z]?$', re.I), 'Serija 5'),
    ('Volvo', re.compile(r'^XC\s?60$', re.I), 'XC60'),
    ('Volvo', re.compile(r'^XC\s?90$', re.I), 'XC90'),
]


def family(make, model):
    for rule_make, pattern, name in FAMILY_RULES:
        if make == rule_make and pattern.search(model or ''):
            return name
    return model


def rank(rows, top=40):
    """rows: (make, model) of each stored OLX car ad (labels, not raw titles)."""
    counts = Counter((make, family(make, model)) for make, model in rows if make and model)
    return [{'make': make, 'model': model, 'stored_ads': n} for (make, model), n in counts.most_common(top)]


def snapshot_rows(path):
    data = json.loads(gzip.decompress(Path(path).read_bytes()))
    tables = data.get('tables', data)
    labels = {r['listing_id']: r for r in tables['dealer_vehicle_labels']}
    for row in tables['car_listings']:
        if row.get('source', 'olx.ba') != 'olx.ba' or row.get('collection_method') not in ('olx_api', 'olx_website'):
            continue
        label = labels.get(row['listing_id'])
        if label:
            yield label['make'], label['model']


def database_rows(env_name):
    from sqlalchemy import create_engine, text
    engine = create_engine(os.environ[env_name], hide_parameters=True)
    with engine.connect() as c, c.begin():
        c.execute(text('SET TRANSACTION READ ONLY'))
        yield from c.execute(text("""SELECT n.make,n.model FROM car_listings c JOIN dealer_vehicle_labels n USING(listing_id)
          WHERE c.source='olx.ba' AND c.collection_method IN ('olx_api','olx_website')""")).all()


def params_from_url(url):
    parts = urlsplit(url)
    if parts.netloc not in {'olx.ba', 'www.olx.ba'} or parts.path.rstrip('/') != '/pretraga':
        raise ConfigError('Paste an https://olx.ba/pretraga?... search URL')
    params = {k: v for k, v in parse_qsl(parts.query) if k not in RESERVED_PARAMS and v}
    if not params:
        raise ConfigError('The URL has no brand/model filter; choose the make and model on OLX first')
    return params


def dump_config(data):
    """indent=2, but short lists of numbers/strings stay on one line so the file is easy to edit."""
    text = json.dumps(data, ensure_ascii=False, indent=2)
    collapse = re.compile(r'\[\s*\n\s*((?:(?:-?\d+|"[^"\n]*"),\s*\n\s*)*(?:-?\d+|"[^"\n]*"))\s*\n\s*\]')
    return collapse.sub(lambda m: '[' + re.sub(r',\s*\n\s*', ', ', m.group(1)) + ']', text) + '\n'


def set_params(config_path, key, url):
    data = json.loads(Path(config_path).read_text(encoding='utf-8'))
    model = next((m for m in data['models'] if m['key'] == key), None)
    if model is None:
        raise ConfigError(f'Unknown model key {key!r}')
    model['olx_params'] = params_from_url(url)
    parse_config(data)  # validate before writing
    Path(config_path).write_text(dump_config(data), encoding='utf-8')
    return model['olx_params']


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    sub = parser.add_subparsers(dest='command', required=True)
    derive = sub.add_parser('derive')
    source = derive.add_mutually_exclusive_group(required=True)
    source.add_argument('--snapshot', type=Path)
    source.add_argument('--database-url-env')
    derive.add_argument('--top', type=int, default=40)
    sub.add_parser('todo')
    setter = sub.add_parser('set')
    setter.add_argument('key')
    setter.add_argument('url')
    args = parser.parse_args(argv)
    try:
        if args.command == 'derive':
            rows = snapshot_rows(args.snapshot) if args.snapshot else database_rows(args.database_url_env)
            print(json.dumps(rank(rows, args.top), ensure_ascii=False, indent=2))
        elif args.command == 'todo':
            config = load_config(args.config)
            missing = config.missing_olx_params()
            for model in config.models:
                if model.key in missing:
                    print(f'{model.key:24} {model.label}')
            print(f'{len(missing)} of {len(config.models)} models still need an OLX filter', file=sys.stderr)
        else:
            print(json.dumps(set_params(args.config, args.key, args.url), ensure_ascii=False))
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
