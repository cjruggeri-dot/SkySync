"""Source-attributed airport movement import. Never infer landings from ADS-B positions."""
import csv
import io
import json
import re
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from threading import Lock

ROOT = Path(__file__).resolve().parent
UPLOAD = ROOT / 'imported_operations.json'
WATCHED = ROOT / 'operations_feed.csv'
LOCK = Lock()
AIRPORTS = {'KJFK','KATL','KLAX','KORD','KPHL','KUNV'}
CATEGORIES = {'Commuter','Regional','Narrow body','Wide body'}
REQUIRED = {'event_id','date','airport','operation','category','source','verification_status'}
MAX_ROWS = 50000

def parse_csv(raw):
    if len(raw.encode('utf-8')) > 2_000_000:
        raise ValueError('CSV exceeds 2 MB')
    rd = csv.DictReader(io.StringIO(raw, newline=''))
    if not rd.fieldnames or not REQUIRED.issubset(set(rd.fieldnames)):
        raise ValueError('CSV needs: '+', '.join(sorted(REQUIRED)))
    records=[]
    for n,row in enumerate(rd,2):
        if n > MAX_ROWS+1: raise ValueError('Maximum 50,000 records per file')
        if not any((v or '').strip() for v in row.values() if isinstance(v,str)):continue
        try:
            event_id=row['event_id'].strip()
            airport=row['airport'].strip().upper()
            day=date.fromisoformat(row['date'].strip()).isoformat()
            operation=row['operation'].strip().upper()
            category=row['category'].strip()
            source=row['source'].strip()
            verification=row['verification_status'].strip().lower()
            runway=(row.get('runway') or '').strip()
            if not event_id or len(event_id)>120 or not re.fullmatch(r'[\w.\-:/]+',event_id):raise ValueError('invalid event_id')
            if airport not in AIRPORTS:raise ValueError('unsupported airport')
            if operation not in ('ARRIVAL','DEPARTURE'):raise ValueError('operation must be ARRIVAL or DEPARTURE')
            if category not in CATEGORIES:raise ValueError('unrecognized category')
            if verification != 'confirmed':raise ValueError('verification_status must be confirmed (source-verified records only)')
            if not source or len(source)>180:raise ValueError('source name is required')
            if len(runway)>40:raise ValueError('runway too long')
            records.append(dict(event_id=event_id,date=day,airport=airport,operation=operation,category=category,source=source,runway=runway,verification_status='confirmed'))
        except (KeyError,AttributeError,ValueError) as exc:
            raise ValueError(f'Row {n}: {exc}') from exc
    return records

def unique(*sets):
    events={}
    for collection in sets:
        for item in collection:
            k=(item['source'],item['event_id'])
            if k in events and item!=events[k]:
                raise ValueError(f'Conflicting event ID {item["event_id"]} for {item["source"]}')
            events[k]=item
    return list(events.values())

def uploaded():
    if not UPLOAD.exists():return []
    return json.loads(UPLOAD.read_text(encoding='utf-8'))

def import_upload(raw):
    records=parse_csv(raw)
    with LOCK:
        old=uploaded()
        merged=unique(old, records)
        if len(merged)>200000:raise ValueError('Maximum 200,000 stored events')
        tmp=UPLOAD.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(merged,indent=2),encoding='utf-8')
        tmp.replace(UPLOAD)
    return {'rows_in_file':len(records),'new_records':len(merged)-len(old),'total_uploaded':len(merged)}

def all_records():
    with LOCK:
        uploaded_rows=uploaded()
        watched_rows=parse_csv(WATCHED.read_text(encoding='utf-8-sig')) if WATCHED.exists() else []
        return unique(uploaded_rows,watched_rows), bool(WATCHED.exists())

def summary(airport):
    rows,watching=all_records()
    airport_rows=[r for r in rows if r['airport']==airport]
    if airport_rows:
        end=max(date.fromisoformat(r['date']) for r in airport_rows)
    else:
        end=date.today()
    start=end-timedelta(days=6)
    by_date=defaultdict(lambda: {'Commuter':0,'Regional':0,'Narrow body':0,'Wide body':0})
    arrivals=0
    departures=0
    included=[]
    for row in airport_rows:
        dt=date.fromisoformat(row['date'])
        if start<=dt<=end:
            included.append(row)
            if row['operation']=='ARRIVAL':
                arrivals+=1
                by_date[row['date']][row['category']]+=1
            else:departures+=1
    daily=[{'date':(start+timedelta(days=i)).isoformat(),'counts':[by_date[(start+timedelta(days=i)).isoformat()][cat] for cat in ('Commuter','Regional','Narrow body','Wide body')]} for i in range(7)]
    return {'airport':airport,'days':daily,'arrivals':arrivals,'departures':departures,'total_records':len(airport_rows),'window_records':len(included),'sources':sorted({r['source'] for r in included}), 'last_date':end.isoformat(),'historical':end<date.today()-timedelta(days=1),'watching_csv':watching, 'status':'SOURCE-ATTESTED IMPORT, NOT INDEPENDENTLY VERIFIED', 'note':'Only records marked confirmed by the supplying source are counted. Aircraft categories and completeness depend on the supplied export. This is not a direct FAA connection.'}
