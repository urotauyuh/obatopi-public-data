"""Fetch public OWCS records without an AI/API key. Publish only validated snapshots."""
import argparse
import copy
import hashlib
import json
import re
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

SCHEDULE = 'https://esports.overwatch.com/en-us/schedule'
RANKINGS = 'https://esports.overwatch.com/en-us/rankings'
JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent


def hydration_objects(html):
    chunks = []
    for match in re.finditer(r'self\.__next_f\.push\((\[.*?\])\)</script>', html, re.S):
        value = json.loads(match[1])
        if len(value) > 1 and isinstance(value[1], str):
            chunks.append(value[1])
    if not chunks:
        raise ValueError('Official page structure changed: no public hydration data')
    for line in ''.join(chunks).splitlines():
        try:
            yield json.loads(line.partition(':')[2])
        except ValueError:
            continue


def walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def schedule_records(html):
    records = {}
    for root in hydration_objects(html):
        for value in walk(root):
            fields = value.get('fields')
            if isinstance(fields, dict) and 'datetime' in fields and 'matchId' in fields:
                key = fields['matchId']
                # Official payload can repeat a record. Conflicting copies are unsafe.
                public = {k: fields.get(k) for k in (
                    'matchId', 'datetime', 'matchStatus', 'team1Name', 'team2Name',
                    'Team 1 Score', 'Team 2 Score', 'region', 'event', 'Stage Name',
                    'Phase Name', 'YouTube Stream Link', 'Twitch Stream Link')}
                if key in records and records[key] != public:
                    raise ValueError('Conflicting official match records')
                records[key] = public
    if not records:
        raise ValueError('Official schedule contained no match records')
    return list(records.values())


def ranking_blocks(html):
    blocks = {}
    for root in hydration_objects(html):
        for value in walk(root):
            if isinstance(value.get('rankingTables'), list) and value.get('title'):
                blocks[value.get('_uid', value['title'])] = value
    if not blocks:
        raise ValueError('Official rankings contained no tables')
    return list(blocks.values())


def norm(name):
    return re.sub(r'[^a-z0-9]', '', str(name).casefold())


def team_map(data):
    names = {}
    for team in data['teams']:
        key = norm(team['name'])
        if key in names:
            raise ValueError('Ambiguous team mapping')
        names[key] = team['id']
    return names


def score(fields):
    status = fields['matchStatus']
    if status in ('scheduled', 'in-progress'):
        return status, None
    if status != 'completed':
        raise ValueError('Unknown official match status')
    result = [fields['Team 1 Score'], fields['Team 2 Score']]
    if (any(type(n) is not int or n < 0 or n > 4 for n in result)
            or max(result) not in (3, 4) or result[0] == result[1]):
        raise ValueError('Invalid completed-match score')
    return status, result


def update_region(original, region, records, blocks, checked):
    data = copy.deepcopy(original)
    names = team_map(data)
    expected_stage = 'Stage 3'  # Versioned coverage; never mix another season/stage.
    eligible = [r for r in records if r.get('region') == region
                and r.get('Stage Name') == expected_stage
                and str(r.get('datetime', '')).startswith('2026-')]
    if not eligible:
        raise ValueError('Expected regional season absent; previous snapshot retained')
    matches = {m['id']: m for m in data['matches']}
    previous = {m.get('officialMatchId'): m for m in data['matches'] if m.get('officialMatchId')}
    source_id = 'official-schedule-daily'
    unresolved = []
    for row in eligible:
        first = (row.get('team1Name') or [None])[0]
        second = (row.get('team2Name') or [None])[0]
        a, b = names.get(norm(first)), names.get(norm(second))
        if not a or not b:
            unresolved.append(row['matchId'])
            continue
        if a == b:
            raise ValueError('Same-team fixture')
        status, result = score(row)
        when = datetime.fromisoformat(row['datetime'].replace('Z', '+00:00'))
        if when.tzinfo is None:
            raise ValueError('Official datetime has no timezone')
        old = previous.get(row['matchId'])
        if old and old.get('status') == 'completed' and status != 'completed':
            raise ValueError('Official completed result regressed')
        match = copy.deepcopy(old) if old else {'id': f'{region}-2026-s3-{row["matchId"]}'}
        playoff = row.get('event') == 'Playoffs'
        match.update(date=when.astimezone(JST).date().isoformat(), startAt=row['datetime'],
                     phase='playoffs' if playoff else 'regular',
                     round=row.get('Phase Name') or row.get('event') or 'Stage 3',
                     home=a, away=b, score=result, status=status,
                     sourceIds=[source_id], format='Stage 3 / ' + str(row.get('event') or ''),
                     archiveUrl=match.get('archiveUrl'), officialMatchId=row['matchId'],
                     watchUrl=row.get('YouTube Stream Link') or data['officialBroadcast'],
                     timeKind='scheduled',
                     note='開始時刻は公式の予定時刻です。実開始時刻とは区別しています。')
        matches[match['id']] = match
    data['matches'] = sorted(matches.values(), key=lambda m: (m['date'], m.get('startAt') or '', m['id']))
    data['sources'] = [s for s in data['sources'] if s['id'] not in (source_id, 'official-rankings-daily')]
    data['sources'].append(dict(id=source_id, title='Overwatch Esports公式 日程・結果',
                                url=SCHEDULE, checkedAt=checked, publisher='Overwatch Esports'))
    table_candidates = [(block, table) for block in blocks
                        if re.match(r'^Stage 3 Rankings\b', block['title'])
                        for table in block['rankingTables'] if table.get('title', '').lower() == region]
    if len(table_candidates) != 1:
        raise ValueError('Expected official ranking table is not unique')
    block, table = table_candidates[0]
    ranking = []
    for position, row in enumerate(table['rows'], 1):
        team = names.get(norm(row['team'][0]['name']))
        stats = {s['title'][0]['name']: s['value'] for s in row['stats']}
        if not team or not re.fullmatch(r'\d+', str(stats.get('Wins', ''))) or not re.fullmatch(r'\d+', str(stats.get('Losses', ''))):
            raise ValueError('Ranking team or W/L invalid')
        ranking.append(dict(rank=position, team=team, wins=int(stats['Wins']),
                            losses=int(stats['Losses']), mapDifference=stats.get('Map', '')))
    if len(ranking) != len(names) or len({r['team'] for r in ranking}) != len(names):
        raise ValueError('Official ranking coverage mismatch')
    note = f'公式掲載表「{block["title"]}」の順序・勝敗です。以後のプレーオフ結果から順位を再計算していません。'
    data['standings'].update(rows=ranking, kind='regular', note=note,
                             sourceUpdatedLabel=block['title'], sourceIds=['official-rankings-daily'])
    data['sources'].append(dict(id='official-rankings-daily', title=block['title'], url=RANKINGS,
                                checkedAt=checked, publisher='Overwatch Esports', note=note))
    # Roster freshness is intentionally not advanced by a score-only fetch.
    data['updateStatus'] = dict(mode='daily-program', automaticRefreshConfigured=True,
        matchesCheckedAt=checked, standingsCheckedAt=checked, rosterCheckedAt=original.get('checkedAt'),
        unresolvedOfficialMatches=unresolved, liveTrackingConfigured=False)
    return data


def download(url):
    request = urllib.request.Request(url, headers={'User-Agent': 'ObatopiPublicData/1.0'})
    with urllib.request.urlopen(request, timeout=40) as response:
        if response.status != 200:
            raise ValueError('Official source unavailable')
        body = response.read(5_000_001)
    if len(body) > 5_000_000:
        raise ValueError('Official source too large')
    return body.decode('utf-8')



EVENT_BASE = 'https://owtics.gg/en-US/esports/tournament'
EVENT_SEEDS = ["2026-owcs-world-finals","2026-owcs-midseason-championship","2026-owcs-champions-clash","2026-owcs-asia-japan-stage-1","2026-owcs-asia-korea-stage-1","2026-owcs-asia-pacific-stage-1","2026-owcs-china-stage-1","2026-owcs-emea-stage-1","2026-owcs-na-stage-1","2026-owcs-asia-japan-stage-2","2026-owcs-asia-korea-stage-2","2026-owcs-asia-pacific-stage-2","2026-owcs-china-stage-2","2026-owcs-emea-stage-2","2026-owcs-na-stage-2","2026-owcs-asia-stage-1","2026-owcs-pre-season-bootcamp"]
REGIONAL = {'2026-owcs-'+s for s in ('asia-japan-stage-3','asia-korea-stage-3','asia-pacific-stage-3','asia-stage-3-grand-finals','china-stage-3','na-stage-3','emea-stage-3')}


def event_record(slug, previous):
    from probe_owtics import decode_html
    url = EVENT_BASE+'/'+slug
    c = decode_html(download(url))
    if c['detailsUrl'] != '/esports/tournament/'+slug or 'OWCS' not in c['title'].upper():
        raise ValueError('Competition mismatch')
    teams = {}
    ids = {}
    for i,t in enumerate(c['teams']):
        key = re.sub('[^a-zA-Z0-9_-]', '', t.get('abbreviation') or '') or 'team'+str(i)
        if key in teams or t['id'] in ids or not t['name']:
            raise ValueError('Ambiguous team')
        teams[key] = t['name']
        ids[t['id']] = key
    phases = {p['id']:p.get('name') or p.get('title') or 'OWCS' for p in c['phases']}
    matches = []
    seen = set()
    results = {}
    for m in c['matches']:
        if m['id'] in seen:
            raise ValueError('Duplicate match')
        seen.add(m['id'])
        if m['status'] == 'UPCOMING' and not (m['teamA'] and m['teamB']):
            continue
        a,b = [ids[m[k]['id']] for k in ('teamA','teamB')]
        time = datetime.fromisoformat(m['scheduledAt'])
        if a == b or time.tzinfo is None or time.year not in (int(slug[:4]),int(slug[:4])+1):
            raise ValueError('Invalid sides or date')
        x=y=None
        if m['status']=='COMPLETED':
            r=m['result']
            x,y=r['teamAScore'],r['teamBScore']
            if not all(type(n)==int and 0<=n<=4 for n in (x,y)) or x==y or m['format']!='FT'+str(max(x,y)) or ids[r['winner']['id']]!=(a if x>y else b):
                raise ValueError('Invalid result')
            results[m['id']]={teams[a]:x,teams[b]:y}
        elif m['status'] not in ('UPCOMING','LIVE'):
            raise ValueError('Unexpected status')
        matches.append([time.isoformat(),a,x,y,b,phases[m['phaseInfo']['id']]])
    if not matches or any(results.get(k)!=v for k,v in previous.get('results',{}).items()):
        raise ValueError('Missing or changed result')
    matches.sort(key=lambda row: datetime.fromisoformat(row[0]))
    ranks=[]
    if len(results)==len(seen):
        for p in sorted(c.get('placements') or [],key=lambda p:p['placementStart']):
            if p['placementStart']!=sum(map(len,ranks))+1:
                ranks=[];break
            ranks.append([ids[t['id']] for t in p['teams']])
        flat=sum(ranks,[])
        if len(set(flat))!=len(teams) or len(flat)!=len(teams):
            ranks=[]
    return dict(name=c['title'],url=url,teams=teams,matches=matches,ranks=ranks,results=results,checkedAt=datetime.now(timezone.utc).isoformat())


def refresh_events(result,errors):
    records=result.setdefault('tournaments',{})
    pending=set(result.get('pendingEvents',[]))
    targets=set(EVENT_SEEDS)|set(records)|pending
    try:
        html=download(EVENT_BASE)
        found=set(re.findall(r'/esports/tournament/(20[2-9][0-9]-owcs-[a-z0-9-]+)',html))
        if not found:
            raise ValueError('Empty event catalogue')
        targets.update(s for s in found if s[:4]>='2026')
    except Exception as exc:
        errors['event:catalog']=str(exc)[:110]
    for slug in sorted(targets-REGIONAL,reverse=True):
        if not re.fullmatch(r'20[2-9][0-9]-owcs-[a-z0-9-]+',slug):
            continue
        try:
            records[slug]=event_record(slug,records.get(slug,{}))
            pending.discard(slug)
        except Exception as exc:
            pending.add(slug)
            errors['event:'+slug]=type(exc).__name__+': '+str(exc)[:110]
    result['pendingEvents']=sorted(pending)

def run(folder, fixture=None):
    checked = datetime.now(timezone.utc).isoformat()
    target = folder / 'data.json'
    baseline = json.loads((target if target.exists() else folder / 'seed.json').read_text('utf-8'))
    result = copy.deepcopy(baseline)
    errors = {}
    try:
        html = lambda key, url: (fixture / (key + '.html')).read_text('utf-8') if fixture else download(url)
        records = schedule_records(html('schedule', SCHEDULE))
        tables = ranking_blocks(html('rankings', RANKINGS))
        for region in ('na', 'emea'):
            try:
                result['regions'][region] = update_region(baseline['regions'][region], region, records, tables, checked)
            except (ValueError, KeyError, TypeError, IndexError) as exc:
                errors[region] = str(exc)
    except Exception as exc:
        errors['official'] = type(exc).__name__ + ': ' + str(exc)
    # Isolate regional failures: one unavailable source never erases another region.
    from cn_adapter import refresh as refresh_cn
    from supplemental_adapter import fetch as fetch_supplement, adapt
    from official_asia import apply as apply_official_asia, URL as ASIA_SCHEDULE
    try:
        result['regions']['cn'] = refresh_cn(baseline['regions']['cn'])
        result['regions']['cn']['updateStatus'].update(mode='daily-program', automaticRefreshConfigured=True, sourceType='official', liveTrackingConfigured=False)
    except Exception as exc:
        errors['cn'] = type(exc).__name__ + ': ' + str(exc)
    for region in ('jp', 'kr', 'pac', 'asia'):
        try:
            record = fetch_supplement(region)
            result['regions'][region] = adapt(baseline['regions'][region], record, region)
            if region == 'asia':
                try:
                    result['regions'][region] = apply_official_asia(result['regions'][region], download(ASIA_SCHEDULE), datetime.now(timezone.utc).isoformat())
                except Exception as exc:
                    errors['asia-official-schedule'] = type(exc).__name__ + ': ' + str(exc)
        except Exception as exc:
            errors[region] = type(exc).__name__ + ': ' + str(exc)
    if not fixture:
        refresh_events(result,errors)
    result['refresh'] = dict(attemptedAt=checked, completedAt=datetime.now(timezone.utc).isoformat(), errors=errors, aiCalls=0,
        automatedRegions=['na', 'emea', 'jp', 'kr', 'cn', 'pac', 'asia'], manualRegions=[],
        rosterMode='separately_verified_not_automated', schedule='00:00 Asia/Tokyo',
        scope='OWCS 2026 onward; tournament catalogue plus regional Stage 3; official NA/EMEA/CN; JP/KR/PAC/Asia third-party supplements explicitly labelled; Asia online schedule official WDG; roster unchanged')
    # One atomic replacement means interrupted runs never publish truncated JSON.
    encoded = json.dumps(result, ensure_ascii=False, indent=2) + '\n'
    temporary = target.with_suffix('.tmp')
    temporary.write_text(encoded, 'utf-8')
    temporary.replace(target)
    print(json.dumps({'ok': not errors, 'errors': errors, 'aiCalls': 0,
                      'sha256': hashlib.sha256(encoded.encode()).hexdigest()}))
    return not errors


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--fixture', type=Path)
    options = parser.parse_args()
    raise SystemExit(0 if run(ROOT, options.fixture) else 1)


