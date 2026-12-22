"""KBO 2027 FA: confirm club announcements, not negotiations or rumours.
No external dependencies. Fail closed: if an official page cannot be verified, keep pending.
"""
import datetime as dt
import email.utils
import html
import json
import pathlib
import re
import time
import urllib.parse
import urllib.request
import unicodedata
from concurrent.futures import ThreadPoolExecutor
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

BASE = pathlib.Path(__file__).resolve().parent
DATA, REVIEW = BASE / 'data.json', BASE / 'review.json'
NOW = dt.datetime.now(ZoneInfo('Asia/Seoul'))
START = dt.date(2026, 11, 16)
# First-party domains verified from the KBO club directory. No news domains.
CLUBS = {
    '삼성': 'samsunglions.com', 'KT': 'ktwiz.co.kr',
    'KIA': 'tigers.co.kr', 'LG': 'lgtwins.com',
    '두산': 'doosanbears.com', 'SSG': 'ssglanders.com',
    'NC': 'ncdinos.com', '한화': 'hanwhaeagles.co.kr',
    '롯데': 'giantsclub.com', '키움': 'heroesbaseball.co.kr'
}
# Official notice indexes checked directly in addition to search discovery.
INDEXES = {
    'SSG': ['https://www.ssglanders.com/media/news'],
    '삼성': ['https://www.samsunglions.com/intro/intro02.asp'],
}
# Search-only discovery; links are NEVER accepted without fetching an actual club page.
SPECULATIVE = re.compile(r'가능성|예상|전망|협상|제안|추측|관심|임박|초읽기|미계약|계약설|논의|보류|유력|오보|부인|아직|물망|할까|\?')
TERM = re.compile(r'(?<!\d)(\d+)\s*년?\s*\+\s*(\d+)\s*년|(?<!\d)(\d+)\s*년')
AMOUNT = re.compile(r'(?:총액|최대|계약금과\s*연봉\s*합계)\s*(\d+(?:\.\d+)?)\s*억\s*원?')
DATE = re.compile(r'(?<!\d)(2026|2027)[.\-/년]\s*(\d{1,2})[.\-/월]\s*(\d{1,2})')
CONFIRM = re.compile(r'(?:FA\s*)?계약(?:을|을\s*최종)?\s*(?:체결|마쳤|완료|했다|해)|FA\s*재계약|FA\s*계약')

class Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.chunks=[];self.anchors=[];self.current_href=None;self.linktext=[];self.hidden=0;self.meta={}
    def handle_starttag(self, tag, attrs):
        attrs=dict(attrs)
        if tag in ('script','style','noscript'):self.hidden+=1
        if tag=='a':self.current_href=attrs.get('href');self.linktext=[]
        if tag=='meta':
            k=(attrs.get('property') or attrs.get('name') or '').lower()
            if k:self.meta[k]=attrs.get('content','')
    def handle_endtag(self, tag):
        if tag in ('script','style','noscript'):self.hidden=max(0,self.hidden-1)
        if tag=='a' and self.current_href is not None:
            self.anchors.append((self.current_href,' '.join(self.linktext)))
            self.current_href=None;self.linktext=[]
    def handle_data(self, data):
        if not self.hidden:
            data=' '.join(data.split())
            if data:self.chunks.append(data)
            if data and self.current_href is not None:self.linktext.append(data)

def host_ok(url, team):
    p=urllib.parse.urlsplit(url)
    host=(p.hostname or '').lower().rstrip('.')
    domain=CLUBS[team]
    return p.scheme=='https' and (host==domain or host=='www.'+domain)

_FETCH_CACHE={}
def fetch(url, team=None):
    if team and not host_ok(url,team):raise ValueError('not a first-party club URL')
    if url in _FETCH_CACHE:return _FETCH_CACHE[url]
    req=urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0 (compatible; KBO-FA-personal-tracker/1.0)'})
    with urllib.request.urlopen(req, timeout=15) as resp:
        final=resp.geturl()
        if team and not host_ok(final,team):raise ValueError('redirect outside club domain')
        raw=resp.read(850000)
        c=resp.headers.get_content_charset() or 'utf-8'
    try:result=(raw.decode(c,errors='replace'), final)
    except LookupError:result=(raw.decode('utf-8',errors='replace'),final)
    _FETCH_CACHE[url]=result
    return result

def extract_date(page):
    # Metadata date has priority; never confuse a dated historical story with a new one.
    for k in ('article:published_time','datepublished','pubdate','date','article:modified_time'):
        value=page.meta.get(k,'')
        if value:
            try:return dt.date.fromisoformat(value[:10])
            except ValueError:pass
    txt=' '.join(page.chunks[:200])
    for m in DATE.finditer(txt):
        try:
            v=dt.date(*map(int,m.groups()))
            if START<=v<=NOW.date():return v
        except ValueError:pass
    return None

def parse_term(text):
    for m in TERM.finditer(text):
        if m.group(1):
            a,b=int(m.group(1)),int(m.group(2))
            if 1<=a<=10 and 1<=b<=5 and a+b<=10:return f'{a}+{b}'
        else:
            yrs=int(m.group(3))
            if 1<=yrs<=10:return yrs
    return None

def analyze_official(url, team, player):
    if not host_ok(url,team):return None
    if team=='KIA' and (m:=re.fullmatch(r'/contents/press/(\d{5,12})',urllib.parse.urlsplit(url).path)):
        raw,final=kia_press_article(m.group(1))
    else:
        raw,final=fetch(url,team)
    page=Page();page.feed(raw)
    published=extract_date(page)
    if published is None or published<START or published>NOW.date():return None
    title=html.unescape(page.meta.get('og:title','')) or ' '.join(page.chunks[:8])
    # Do not accept a page about another player merely because footer links mention target.
    main=' '.join(page.chunks)
    if player not in title and player not in main[:1300]:return None
    # A contract statement, name, duration and total must be in ONE local passage,
    # not cobbled together from unrelated sidebar articles or historical stats.
    snippets=[]
    for match in re.finditer(re.escape(player),main):
        if match.start()>6500:break
        s=main[max(0,match.start()-100):match.start()+250]
        if not (CONFIRM.search(s) and ('FA' in s or '자유계약' in s)) :continue
        if SPECULATIVE.search(s):continue
        t=parse_term(s);a=AMOUNT.search(s)
        if t is None or not a:continue
        value=float(a.group(1))
        if 0<value<=500:snippets.append((t,value))
    if not snippets:return None
    if len(set((str(x),y) for x,y in snippets))>1:return None
    years,total=snippets[0]
    if team=='KIA':
        signing=re.search(r'(?<!\d)(\d{1,2})일\s*(?:오전|오후)?[^.!?]{0,85}'+re.escape(player)+r'(?:와|과)[^.!?]{0,180}계약',main)
        if signing:
            for offset in range(4):
                day=published-dt.timedelta(days=offset)
                if day.day==int(signing.group(1)) and day>=START:
                    published=day
                    break
    # The official page's domain determines SIGNING club; supports transfers.
    return {'team':team,'years':years,'total':total,'date':published.isoformat(),
            'sources':[final], 'verification':'구단 공식 홈페이지 원문 확인'}

KIA_PRESS='https://tigers.co.kr/v1/article/'
KIA_DETAIL='https://tigers.co.kr/contents/press/'

def kia_request(path, params):
    raw,_=fetch(KIA_PRESS+path+'?'+urllib.parse.urlencode(params),'KIA')
    result=json.loads(raw)
    if result.get('name')!='tigers-api' or not isinstance(result.get('data'),dict):
        raise ValueError('unexpected KIA press response')
    return result['data']

def kia_press_links(names):
    result=kia_request('getArticleList',{'article.boardCode':'press_release','search.pos':0,'search.max':25})
    out=[]
    for article in result['list']:
        seq=str(article.get('artcSeq',''))
        title=article.get('artcTitle','')
        if re.fullmatch(r'\d{5,12}',seq) and relevant_press_title(title,names):
            out.append(KIA_DETAIL+seq)
    return list(dict.fromkeys(out))

def kia_press_article(seq):
    result=kia_request('detail',{'article.boardCode':'press_release','article.artcSeq':seq})
    a=result['article']
    if str(a.get('artcSeq'))!=seq or a.get('boardCode')!='press_release':
        raise ValueError('KIA article identity mismatch')
    published=dt.datetime.fromtimestamp(int(a['regDttm'])/1000,ZoneInfo('Asia/Seoul')).date()
    title=html.escape(a['artcTitle'],quote=True)
    document=f'<meta property="og:title" content="{title}"><meta property="date" content="{published}">'
    return document+'<h1>'+title+'</h1>'+a['artcContent'],KIA_DETAIL+seq

def official_links_from_index(index_url,team,players):
    raw,final=fetch(index_url,team)
    page=Page();page.feed(raw)
    links=[]
    for href,title in page.anchors:
        url=urllib.parse.urljoin(final,href)
        if host_ok(url,team) and any(n in title for n in players) and re.search('FA|계약|재계약',title):
            links.append(url)
    # Some club sites render links as JS routes rather than anchor elements.
    if team=='SSG':
        for idx in re.findall(r'(?:detail\?idx=|/detail/)(\d{3,8})',raw):
            links.append(f'https://www.ssglanders.com/media/news/detail?idx={idx}')
    return list(dict.fromkeys(links))[:25]

def search_links(team):
    # One query PER CLUB (not per player), to avoid excessive 503s and delays.
    q=f'site:{CLUBS[team]} "FA" "계약" 2026'
    url='https://www.bing.com/search?'+urllib.parse.urlencode({'q':q,'format':'rss'})
    raw,_=fetch(url)
    root=ET.fromstring(raw)
    links=[]
    for item in root.findall('./channel/item')[:30]:
        link=(item.findtext('link') or '').strip()
        if host_ok(link,team):links.append(link)
    return links


# Feeds are a separate discovery channel. Headlines or aggregator pages alone never
# confirm a deal. Require agreeing terms in two publisher bodies and actual
# attribution of the signing to the club in at least one of them.
PRESS_FEEDS = {
    'yna.co.kr': 'https://www.yna.co.kr/rss/sports.xml',
    'newsis.com': 'https://www.newsis.com/RSS/sports.xml',
    'hani.co.kr': 'https://www.hani.co.kr/rss/sports/',
}
PRESS_PATH = {
    'yna.co.kr': re.compile(r'^/(?:amp/)?view/AKR\d+/?$'),
    'newsis.com': re.compile(r'^/view/NISX\d+_\d+/?$'),
    'hani.co.kr': re.compile(r'^/arti/sports/baseball/\d+\.html$'),
}
PRESS_VERIFY = '구단 공식 발표 인용 보도 2곳 일치'
FA_CUE = re.compile(r'(?<![A-Za-z])FA(?![A-Za-z])|자유계약|프리에이전트', re.I)
PRESS_TITLE_CUE = re.compile(r'계약|잔류|이적|영입|트레이드')
NON_FA = re.compile(r'비\s*[-·]?\s*FA|FA가\s*아닌', re.I)
SENTENCE_BREAK = re.compile(r'(?<=[.!?])\s+')
# Deliberately exclude offers, interest, predicted outcomes and speculation.
SIGNED = re.compile(r'계약(?:을|에|으로)?\s*(?:체결|맺|마쳤|완료|성사|합의했|했)|계약했다고')
ANNOUNCED = re.compile(r'(?:계약|체결|맺).{0,45}(?:발표했|밝혔|공개했)')
PRESS_TOTAL = re.compile(r'(?:총액\s*(?:최대\s*)?|최대\s*(?:\d+\s*년\s*)?)(\d+(?:\.\d+)?)\s*억\s*원?')
DATE_IN_SENTENCE = re.compile(r'(?<!\d)(\d{1,2})일(?:\s|[,에])')
TEAM_WORDS = {team: re.compile(r'(?<![A-Za-z])'+re.escape(team)+r'(?![A-Za-z])', re.I) for team in CLUBS}

def publisher_ok(url, domain):
    p=urllib.parse.urlsplit(url)
    return (p.scheme=='https' and p.hostname in (domain,'www.'+domain)
            and p.username is None and p.password is None and bool(PRESS_PATH[domain].fullmatch(p.path)))

def relevant_press_title(title, names):
    return ('FA' in title.upper() or '자유계약' in title) and '계약' in title and any(n in title for n in names)

def candidate_press_title(title, names):
    # A headline is for discovery, not proof of the type or terms of a deal.
    return (any(n in title for n in names)
            and bool(FA_CUE.search(title) or PRESS_TITLE_CUE.search(title)))

def press_passages(chunks):
    for i, raw in enumerate(chunks):
        chunk = unicodedata.normalize('NFKC', raw)
        context = [unicodedata.normalize('NFKC', part) for part in chunks[max(0,i-3):i]]
        yield chunk, context
        # Separately read signing sentences; an old contract in the same
        # paragraph must not obscure the current signing amount.
        sentences = SENTENCE_BREAK.split(chunk)
        if len(sentences)>1:
            for j, sentence in enumerate(sentences):
                yield sentence, context + sentences[max(0,j-2):j]

def feed_links(domain, url, names):
    raw,final=fetch(url)
    if urllib.parse.urlsplit(final).hostname not in (domain,'www.'+domain):
        raise ValueError('unexpected feed publisher')
    items=ET.fromstring(raw).findall('./channel/item')
    out=[]
    for item in items:
        title=unicodedata.normalize('NFKC',html.unescape(item.findtext('title') or ''))
        link=(item.findtext('link') or '').strip()
        if not publisher_ok(link,domain) or not candidate_press_title(title,names):
            continue
        for name in names:
            if name in title:out.append((name,link))
    return list(dict.fromkeys(out))[:32]

# A sign-and-trade is one deal: the signing club and destination must be
# independently corroborated together, not inferred from the nearest club name.
TRADE_CUE = re.compile(r'사인\s*(?:앤드?|&|엔드?)\s*트레이드|계약(?:한|을)?\s*(?:후|뒤|승계)')
TRADE_CONFIRM = re.compile(r'트레이드를?\s*(?:단행했|발표했|실시했)|트레이드(?:로)?\s*영입했')
HISTORICAL = re.compile(r'20\d{2}\s*년|지난\s*(?:겨울|시즌|FA)|첫\s*FA')
TRADE_SIGNED = re.compile(r'계약한|계약을?\s*(?:맺었|체결했)|맺은\s*\d+|체결한\s*\d+')
CLUB_ALIAS = {'케이티': 'KT'}

def trade_evidence(chunks, title, player, published, final):
    if not TRADE_CUE.search(title + ' ' + ' '.join(chunks)):
        return None, False
    results, suspect = {}, False
    name = re.escape(player)
    for i, chunk in enumerate(chunks):
        if player not in chunk:continue
        neighbors = chunks[max(0,i-2):i+3]
        context = ' '.join(neighbors)
        if not TRADE_CUE.search(context) or not FA_CUE.search(context):continue
        variants = SENTENCE_BREAK.split(chunk)
        for s in dict.fromkeys(variants):
            if player not in s or not TRADE_SIGNED.search(s):continue
            if not re.search(r'트레이드|보내|옮긴|승계|넘겨받', s):continue
            suspect = True
            if not 35<=len(s)<=700 or SPECULATIVE.search(s) or NON_FA.search(s) or HISTORICAL.search(s):
                continue
            if NON_FA.search(title) or not TRADE_CUE.search(context):continue
            year=parse_term(s)
            totals={float(m.group(1)) for m in PRESS_TOTAL.finditer(re.sub(r'연봉\s*총액','연봉',s))}
            if year is None or len(totals)!=1:continue
            total=next(iter(totals))
            if not 0<total<=500:continue
            # Do not borrow a different player's signing or a different trade
            # from the title. The two clubs must have explicit roles locally.
            roles=set()
            for signer in CLUBS:
                aliases=[signer,*(a for a,t in CLUB_ALIAS.items() if t==signer)]
                signword=r'(?<![A-Za-z])(?:'+ '|'.join(map(re.escape,aliases)) +r')(?![A-Za-z])'
                signer_form=signword+r'(?:\s*\(KT\))?(?:\s*위즈)?(?:와|과)'
                before_terms=rf'{signword}\s*(?:구단은|은|는)(?=[^.!?]{{0,140}}계약한\s+{name})'
                if not (re.search(signer_form,s,re.I) or re.search(before_terms,s,re.I)):continue
                for dest in CLUBS:
                    if dest==signer:continue
                    d=r'(?<![A-Za-z])'+re.escape(dest)+r'(?![A-Za-z])'
                    # Explicit hand-off/continuation, or destination club taking the contract.
                    moved=rf'{d}(?:\s*베어스)?(?:에(?:\s*보내)|으로(?:\s*옮)|에서(?:\s*새\s*출발)|이\s*(?:그대로\s*)?넘겨받|은\s*[^.!?]{{0,95}}계약을\s*승계)'
                    if not re.search(moved,s,re.I):continue
                    roles.add((signer,dest))
            if len(roles)!=1:continue
            signer,dest=next(iter(roles))
            attributed=(bool(ANNOUNCED.search(s) or re.search(r'\d{1,2}일\s*발표했다',s))
                        or any(player in part and not SPECULATIVE.search(part) and TRADE_CONFIRM.search(part)
                               and re.search(r'발표했|밝혔',part) for part in neighbors))
            key=signer,dest,str(year),total
            c={'team':dest,'signing_team':signer,'type':'sign_and_trade','years':year,'total':total,
               'date':published.isoformat(),'sources':[final],
               'verification':PRESS_VERIFY+' · 사인 앤드 트레이드'}
            if key not in results or attributed:results[key]=(c,attributed)
    return (next(iter(results.values())) if len(results)==1 else None), suspect

def parse_press_body(raw, final, player, domain):
    if not publisher_ok(final,domain):return None
    page=Page();page.feed(raw)
    published=extract_date(page)
    if published is None or not START<=published<=NOW.date() or (NOW.date()-published).days>21:
        return None
    title=unicodedata.normalize('NFKC',html.unescape(page.meta.get('og:title','')))
    if (not candidate_press_title(title,[player]) or SPECULATIVE.search(title)
            or NON_FA.search(title)):return None
    # Require the same player, plausible terms and completed signing together
    # in a body paragraph. Match team as the subject, not a former club mentioned
    # later in the article. Reject ambiguous amounts or teams rather than guess.
    chunks=[unicodedata.normalize('NFKC', part) for part in page.chunks[:260]]
    trade, suspect=trade_evidence(chunks,title,player,published,final)
    if trade or suspect:return trade
    hits={}
    for s, context in press_passages(chunks):
        if not 35<=len(s)<=700 or player not in s or not (SIGNED.search(s) or '영입했다' in s and FA_CUE.search(s)):
            continue
        if NON_FA.search(s) or SPECULATIVE.search(s):continue
        if not FA_CUE.search(s):
            if not ANNOUNCED.search(s):continue
            if not FA_CUE.search(title) and not any(
                player in part and FA_CUE.search(part) and not NON_FA.search(part)
                for part in context
            ):continue
        year=parse_term(s)
        totals={float(m.group(1)) for m in PRESS_TOTAL.finditer(re.sub(r'연봉\s*총액','연봉',s))}
        if year is None or len(totals)!=1:continue
        total=next(iter(totals))
        # Ignore comparisons to former deals and option payouts in the same text.
        if not 0<total<=500:continue
        subject=s[:s.find(player)]
        teams=[t for t,pattern in TEAM_WORDS.items() if pattern.search(subject) and pattern.search(title)]
        if len(teams)!=1:continue
        # A second announcement on the next calendar day may recap yesterday's
        # news. Read the announcement day from the signing statement if possible.
        announced_day=published
        if (m:=DATE_IN_SENTENCE.search(subject)):
            for offset in range(4):
                candidate=published-dt.timedelta(days=offset)
                if candidate.day==int(m.group(1)):
                    announced_day=candidate
                    break
        if not START<=announced_day<=NOW.date():continue
        key=(teams[0],str(year),total)
        old=hits.get(key)
        attributed=bool(ANNOUNCED.search(s))
        if old is None or (attributed and not old[1]):
            hits[key]=({'team':teams[0],'years':year,'total':total,'date':announced_day.isoformat(),
                        'sources':[final],'verification':PRESS_VERIFY},attributed)
    return next(iter(hits.values())) if len(hits)==1 else None

def press_contracts(names, warnings, trade_candidates=None):
    evidence={name:{} for name in names}
    if not names:return evidence
    references=[]
    with ThreadPoolExecutor(max_workers=6) as pool:
        feeds={domain:pool.submit(feed_links,domain,url,names) for domain,url in PRESS_FEEDS.items()}
        for domain,task in feeds.items():
            try:references.extend((domain,name,url) for name,url in task.result())
            except Exception as exc:warnings.append({'source':domain,'error':type(exc).__name__})
        jobs={(domain,name,url):pool.submit(fetch,url) for domain,name,url in references}
        for (domain,name,url),task in jobs.items():
            try:
                hit=parse_press_body(*task.result(),name,domain)
                if not hit:continue
                c,attributed=hit
                if c.get('type')=='sign_and_trade' and trade_candidates is not None:
                    trade_candidates.add(name)
                key=(c['team'],c.get('signing_team'),str(c['years']),c['total'],c['date'])
                per_outlet=evidence[name].setdefault(key,{})
                old=per_outlet.get(domain)
                if old is None or (attributed and not old[1]):per_outlet[domain]=(c,attributed)
            except Exception as exc:warnings.append({'source':domain,'error':type(exc).__name__})
    verified={}
    for name,groups in evidence.items():
        # A conflicting credible report goes to no automatic decision.
        if len(groups)!=1:continue
        outlets=next(iter(groups.values()))
        if len(outlets)<2 or not any(a for _,a in outlets.values()):continue
        results=[c for c,_ in outlets.values()]
        verified[name]={**results[0],'sources':[c['sources'][0] for c in results]}
    return verified

def pending_contract_events(data, newly_found):
    # Keep a durable queue across sweeps. notify.py records confirmed delivery
    # independently, so bringing the event forward causes retries, not spam.
    matched={p['name']:p.get('contract') for p in data['players']}
    try: old=json.loads(REVIEW.read_text(encoding='utf-8')).get('new_contracts',[])
    except (OSError,ValueError,AttributeError):old=[]
    events={}
    for event in old+newly_found:
        c=matched.get(event.get('name'))
        if c and c.get('team')==event.get('to') and c.get('total')==event.get('total'):
            events[(event['name'],event['to'],float(event['total']))]=event
    return list(events.values())

def main():
    data=json.loads(DATA.read_text(encoding='utf-8'))
    unmatched=[p for p in data['players'] if not p.get('contract')]
    names={p['name'] for p in unmatched}
    errors=[];candidates=[];new=[]
    # Repair previously detected false-positive contract without suppressing future real news.
    for p in data['players']:
        c=p.get('contract') or {}
        if p['name']=='구자욱' and c.get('verification','').startswith('언론사 2곳'):
            p.pop('contract',None)
            if p not in unmatched:unmatched.append(p)
            names.add(p['name'])
            print('Removed unverified previous classification: 구자욱')
    by_team={team:[] for team in CLUBS}
    for p in unmatched:
        for team in CLUBS:by_team[team].append(p['name'])
    discovered={team:[] for team in CLUBS}
    kia_error=None
    if names:
        try:discovered['KIA']+=kia_press_links(names)
        except Exception as exc:kia_error={'team':'KIA','source':'구단 보도자료 API','error':type(exc).__name__}
    for team,urls in INDEXES.items():
        for idx in urls:
            try:discovered[team]+=official_links_from_index(idx,team,names)
            except Exception as exc:errors.append({'player':'공식 발표 검색','team':team,'error':str(exc)[:160]})
    # Search indexes + first-party search links ONCE per team.
    discovery_errors=[kia_error] if kia_error else []
    for team in CLUBS:
        try:discovered[team]+=search_links(team)
        except Exception as exc:discovery_errors.append({'team':team,'error':str(exc)[:160]})
        discovered[team]=list(dict.fromkeys(discovered[team]))[:35]
    if len(discovery_errors)>=len(CLUBS) and not any(discovered.values()):
        errors.append({'player':'공식 홈페이지 검색','error':'모든 구단 검색 경로 접속 실패'})
    # Fetch a club story once, reuse for all candidate players.
    official_hits={name:[] for name in names}
    for team,links in discovered.items():
        for url in links:
            for p in unmatched:
                try:
                    result=analyze_official(url,team,p['name'])
                    if result:official_hits[p['name']].append(result)
                except Exception as exc:
                    # Blocked pages are not proofs of contracts; record diagnostics only.
                    discovery_errors.append({'team':team,'error':str(exc)[:160]})
                    break
    trade_candidates=set()
    press_hits=press_contracts(names,discovery_errors,trade_candidates)
    for p in unmatched:
        name=p['name'];choices=official_hits.get(name,[]) or ([press_hits[name]] if name in press_hits else [])
        if name in press_hits and press_hits[name].get('type')=='sign_and_trade':
            # A first-party signing notice and a matching verified trade are
            # not conflicting deals: that contract goes with the player.
            trade=press_hits[name]
            if all(c['team'] in (trade['team'],trade['signing_team']) and
                   str(c['years'])==str(trade['years']) and c['total']==trade['total']
                   for c in official_hits.get(name,[])):
                choices=[trade]
            else:
                choices=[*official_hits[name],trade]
        elif name in trade_candidates:
            # Don't freeze the original signer as the destination while
            # an explicit but not yet corroborated trade is being checked.
            candidates.append({'player':name,'reason':'사인 앤드 트레이드 교차 확인 필요'})
            continue
        unique={(c['team'],str(c['years']),c['total']):c for c in choices}
        if len(unique)==1:
            contract=next(iter(unique.values()))
            p['contract']=contract
            new.append({'name':name,'from':p['team'],'to':contract['team'],
                        'years':contract['years'],'total':contract['total'],
                        'sources':contract['sources'],'verification':contract.get('verification'),
                        **({'signing_team':contract['signing_team'],'type':contract['type']}
                           if contract.get('type')=='sign_and_trade' else {})})
            print('OFFICIAL VERIFIED:',name,contract['team'],contract['years'],contract['total'])
        elif unique:
            candidates.append({'player':name,'reason':'공식 페이지 간 정보 충돌 / 검토 필요',
                               'sources':[c['sources'][0] for c in unique.values()]})
    data['checked_at']=NOW.isoformat(timespec='seconds')
    if new:data['updated_at']=data['checked_at']
    DATA.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    # Existing notify.py only uses new_contracts and errors; compatible schema.
    REVIEW.write_text(json.dumps({'checked_at':data['checked_at'],'new_contracts':pending_contract_events(data,new),
        'candidates':candidates,'errors':errors[:15], 'discovery_errors':discovery_errors[:30]},ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print('New confirmed:',len(new),'Errors:',len(errors),'Discovery warnings:',len(discovery_errors),'Review:',len(candidates))

if __name__=='__main__':main()
