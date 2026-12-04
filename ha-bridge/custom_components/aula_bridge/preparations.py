"""Create private, source-linked preparation reminders on explicitly mapped calendars."""
from datetime import date, datetime, time, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.parse import quote
from zoneinfo import ZoneInfo

LOCAL = ZoneInfo('Europe/Copenhagen')
MONTHS = 'januar februar marts april maj juni juli august september oktober november december'.split()


def load_targets(path):
    try:
        targets = json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if not isinstance(targets, dict) or not all(isinstance(v, dict) and
            re.fullmatch(r'calendar\.[a-z0-9_]+', v.get('entity', '')) and
            re.fullmatch(r'[a-z0-9]+@group\.calendar\.google\.com', v.get('calendar', ''))
            for v in targets.values()):
        raise ValueError('invalid_calendar_mapping')
    if len({v['calendar'] for v in targets.values()}) != len(targets):
        raise ValueError('duplicate_calendar_mapping')
    return targets


def plan_reminders(source, result, children, targets, today):
    if result['status'] != 'ok' or result['relevance'] != 'action' or result['uncertainties']:
        return []
    texts = [source.get('title'), source.get('content')]
    texts += [m.get('text') for m in source.get('messages', []) + source.get('attachments', [])]
    evidence = ' '.join(' '.join(t.split()) for t in texts if isinstance(t, str)).casefold()
    plans = {}
    entries = result.get('preparations')
    if not isinstance(entries, list) or len(entries) > 12:
        raise ValueError('invalid_preparations')
    for row in entries:
        child = row['child_id']
        if child not in children or child not in targets:
            raise ValueError('unknown_preparation_child')
        day = date.fromisoformat(row['activity_date'])
        if day <= today:
            continue
        if day > today + timedelta(days=366):
            raise ValueError('unconfirmed_year')
        task = ' '.join(row['task_quote'].split())
        stamp = ' '.join(row['date_quote'].casefold().split())
        if not (4 <= len(task) <= 350 and task.casefold() in evidence and 2 <= len(stamp) <= 100 and stamp in evidence):
            raise ValueError('unverified_quote')
        month = MONTHS[day.month - 1]
        date_pattern = rf'(?<!\d)0?{day.day}(?:\s*[/.-]\s*0?{day.month}(?!\d)|\.?\s+{month}\b)'
        match = re.search(date_pattern, stamp)
        if not match:
            raise ValueError('unverified_date')
        year = re.match(r'[\s./-]+(\d{4}|\d{2})\b', stamp[match.end():])
        if year and int(year[1]) not in (day.year, day.year % 100):
            raise ValueError('unverified_year')
        start = datetime.combine(day - timedelta(days=1), time(16), LOCAL)
        title = ' '.join(row['summary'].split())
        if not 3 <= len(title) <= 120 or re.search(r'https?://|@', title):
            raise ValueError('invalid_preparation_title')
        if child in plans:
            raise ValueError('ambiguous_preparation')
        kind, number = re.fullmatch(r'aula-(thread|post)-(\d+)', source['source_id']).groups()
        marker = f'[Aula:{kind}:{number}]'
        plans[child] = dict(child=child, start=start.isoformat(), end=(start + timedelta(hours=1)).isoformat(),
                            title=title, description=task+'\n\n'+marker, marker=marker)
    return list(plans.values())


async def sync_reminder(hass, target, plan, *, preview=False):
    from homeassistant.helpers import config_entry_oauth2_flow as oauth, entity_registry
    entry = entity_registry.async_get(hass).async_get(target['entity'])
    if not entry or entry.platform != 'google' or not entry.config_entry_id:
        raise ValueError('missing_google_calendar')
    config = hass.config_entries.async_get_entry(entry.config_entry_id)
    session = oauth.OAuth2Session(hass, config, await oauth.async_get_config_entry_implementation(hass, config))
    url = 'https://www.googleapis.com/calendar/v3/calendars/'+quote(target['calendar'], safe='')+'/events'

    async def request(method, suffix='', **kwargs):
        async with await session.async_request(method, url+suffix, **kwargs) as response:
            response.raise_for_status()
            return await response.json()

    params = {'q': plan['marker'], 'maxResults': 100, 'showDeleted': 'false'}
    found = []
    while True:
        page = await request('GET', params=params)
        found.extend(e for e in page.get('items', []) if plan['marker'] in (e.get('description') or '').splitlines())
        if not page.get('nextPageToken'):
            break
        params['pageToken'] = page['nextPageToken']
    if len(found) > 1:
        raise ValueError('duplicate_calendar_marker')
    event_id = sha256((target['calendar']+plan['marker']).encode()).hexdigest()
    body = {'summary':plan['title'], 'description':plan['description'], 'transparency':'transparent',
            'start':{'dateTime':plan['start'],'timeZone':str(LOCAL)}, 'end':{'dateTime':plan['end'],'timeZone':str(LOCAL)},
            'reminders':{'useDefault':False,'overrides':[{'method':'popup','minutes':0}]}}
    quiet = {'sendUpdates':'none','conferenceDataVersion':1}
    if not found:
        if preview:
            return 'would_create'
        await request('POST', params=quiet, json={**body, 'id':event_id, 'conferenceData':None, 'attendees':[]})
        return 'created'
    current = found[0]
    if current.get('attendees') or current.get('conferenceData') or current.get('hangoutLink') or current.get('recurrence'):
        raise ValueError('calendar_event_needs_review')
    def same_boundary(key):
        value = current.get(key, {}).get('dateTime')
        return bool(value) and datetime.fromisoformat(value) == datetime.fromisoformat(plan[key])

    same_time = same_boundary('start') and same_boundary('end')
    if current['id'] != event_id:
        if same_time and current.get('reminders') == body['reminders']:
            return 'existing'  # Already entered manually with this precise source marker.
        raise ValueError('existing_manual_reminder_differs')
    if same_time and all(current.get(k)==body[k] for k in ('summary','description','reminders')):
        return 'existing'
    if preview:
        return 'would_update'
    await request('PATCH','/'+quote(event_id,safe=''), params=quiet, headers={'If-Match':current['etag']}, json=body)
