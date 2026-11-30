"""Deterministic named dates and a check against model month/day substitutions."""
import calendar
from datetime import datetime
import re

MONTHS={name.lower():i for i,name in enumerate(calendar.month_name) if i}
MONTHS.update(dict(zip(('enero','febrero','marzo','abril','mayo','junio','julio','agosto','septiembre','octubre','noviembre','diciembre'),range(1,13))))
MONTH='(?:'+'|'.join(MONTHS)+')'
DATE=rf'(?:(?P<day1>\d{{1,2}})(?!\d)(?:st|nd|rd|th)?\s+(?:(?:of|de)\s+)?(?P<month1>{MONTH})|(?P<month2>{MONTH})(?:\s+(?P<day2>\d{{1,2}})(?!\d)(?:st|nd|rd|th)?)?)(?:,?\s+(?P<year>20\d{{2}}))?\b'
PREFIX=r'(?:(?:please |could you |can you )?(?:move|postpone|reschedule|defer|snooze)(?: (?:this|it|that|this task))?(?: (?:to|until|for))?|remind me(?: (?:on|in))?|(?:muévelo|muevelo|posponer)(?: (?:al|para el|para))?)\s+'


def parts(match, now, zone=None):
    month=MONTHS[(match['month1'] or match['month2']).lower()]
    day=int(match['day1'] or match['day2'] or 1)
    local=datetime.fromtimestamp(now,zone)
    year=int(match['year']) if match['year'] else local.year
    try:target=local.replace(year=year,month=month,day=day,hour=9,minute=0,second=0,microsecond=0)
    except ValueError:raise ValueError('That date does not exist. Please use a valid calendar date.') from None
    if not match['year'] and target<=local:
        target=target.replace(year=year+1)
    return target


def direct(text, now, zone=None):
    """Named date plus optional rename, applied together without inference."""
    text=text.strip(' .!')
    match=re.fullmatch(PREFIX+DATE+r'(?:\s+and\s+(?:call|rename|name)\s+(?:it|this|that)(?:\s+to)?\s+(?P<title>.+))?',text,re.I)
    if not match:
        rename=re.fullmatch(r'(?:please )?(?:rename|call|name) (?:it|this|this task)(?: to)? ["“]([^"”]+)["”]',text,re.I)
        return {'kind':'edit','title':rename[1]} if rename else None
    target=parts(match,now,zone)
    result={'kind':'edit','remind_at':target.astimezone().isoformat()}
    if match['title']:
        result['title']=match['title'].strip(' "“”')
    return result


def check(text, intent, now, zone=None):
    if intent.get('kind')!='edit' or not intent.get('remind_at'):return
    # Quoted titles are not dates. For complex or contradictory date references,
    # leave interpretation to the model instead of guessing which mention wins.
    plain=re.sub(r'"[^"]*"|“[^”]*”','',text)
    match=re.search(PREFIX+DATE,plain,re.I)
    if not match or re.search(r'\b(?:not|don.t|never|if|unless)\b',plain[:match.end()],re.I):return
    expected=parts(match,now,zone)
    actual=datetime.fromisoformat(intent['remind_at']).astimezone(zone)
    if (actual.year,actual.month)!=(expected.year,expected.month) or ((match['day1'] or match['day2']) and actual.day!=expected.day):
        raise ValueError('The interpreted date didn’t match your note. Nothing was changed. Please send the date again.')
