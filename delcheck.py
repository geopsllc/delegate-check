#!/usr/bin/env python3

# Imports
import os
import sys
import json
import math
import time
import asyncio
import aiohttp
import hashlib
import configparser
from bisect import bisect_right
from urllib.parse import quote

# Network APIs: the entries of the optional [nodes] section in config.ini add to these or replace them.
# The kind of network (ARK Core, Mainsail or IceRoot) and all of its parameters are read from the API.
NODES = {
    'Ark': 'https://api.ark.io/api',
    'tArk': 'https://testnet.mainsailhq.com/api',
    'tRoot': 'https://api-testnet.iceroot.com/api' # the relay; its indexer is expected at /indexer/api
}

# Settings
ERROR_ALERT_AFTER = 3 # consecutive failed runs before an API error alert is sent
MISSED_SECS = 86400 # missed turns are counted over the last 24 hours
PAGE = 100 # most entries the APIs return per request
NEWEST = 10 # blocks of a delegate requested per run, the older ones are in the cache
API_ATTEMPTS = 3 # tries per API request before giving up
API_TIMEOUT = 10 # seconds per attempt
API_RETRY_DELAY = 2 # seconds to wait before the 2nd attempt, doubled before the 3rd (waits grow with each retry)
# 502/503/504 come at once from the load balancer in front of the API when it picks a backend that is down
# (2026-12-16: about 1 in 4 requests on api.ark.io). The next try usually reaches a working one, so these
# get more, quicker retries of their own instead of counting against API_ATTEMPTS.
GATEWAY_DELAYS = [0.3, 1, 2, 3, 5] # seconds before each extra try after a 502/503/504
MAX_RETRY_AFTER = 10 # longest 429 Retry-After (seconds) that is waited out; longer ones give up for this run
RUN_DEADLINE = 45 # seconds after start when no new API request is begun, so a run ends before the next cron minute
CONNECTIONS = 10 # most simultaneous requests per API
SETTLE_BLOCKS = 2 # newest blocks to ignore: the servers behind an API can be a block apart
INFO_REFRESH = 3600 # seconds between re-reads of a network's parameters (seats, block time, milestones)
ROUND_FETCHES = 40 # most past rounds looked up per ARK Core network in one run; the rest follow in the next runs
CACHE_FILE = 'cache.json' # network parameters, round members and delegate blocks, safe to delete
CONFIG_FILE = 'config.ini'
AVATAR = 'https://www.shareicon.net/download/128x128//2015/09/17/102426_freebsd_512x512.png' # of the Discord messages

class ApiError(Exception):

    # status is the HTTP status of the last attempt, or None for timeouts, connection errors and the like
    def __init__(self, reason, status=None):
        super().__init__(reason)
        self.status = status

# Functions
def names(text):

    return [name for name in text.replace(',', ' ').split() if name]

def convert_config():

    # Writes config.ini from the config.py of versions before 2.0, which is left alone
    import config
    old_nodes = getattr(config, 'nodes', {})
    old = dict((name, value) for name, value in config.delegates.items() if name != 'DArk') # the devnet is gone
    webhook = getattr(config, 'discord_webhook', '')
    enabled = getattr(config, 'discord_enabled', 'no') == 'yes'
    lines = ['; Converted from config.py, see config.example.ini for all settings', '', '[delegates]']
    lines += [name + ' = ' + ', '.join(value) for name, value in old.items()]
    lines += ['', '[discord]', ('' if enabled else '; ') + 'webhook = ' + webhook,
        'mention = ' + getattr(config, 'discord_id', '').strip('<@>'), 'quiet = t, d']
    lines += ['', '[heartbeat]', 'url = ' + getattr(config, 'heartbeat_url', ''), '', '[nodes]']
    lines += [name + ' = ' + old_nodes[name] for name in old if name in old_nodes and old_nodes[name] != NODES.get(name)]

    # It holds the webhook address, so only the owner may read it
    with os.fdopen(os.open(CONFIG_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as file:
        file.write('\n'.join(lines) + '\n')
    print('Converted config.py to ' + CONFIG_FILE + ', config.py is no longer used', file=sys.stderr)

def read_config():

    if not os.path.exists(CONFIG_FILE) and os.path.exists('config.py'):
        convert_config()

    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str # keep the case of the network names
    parser.read(CONFIG_FILE)
    if not parser.has_section('delegates'):
        sys.exit('No [delegates] in ' + CONFIG_FILE + ', copy config.example.ini to ' + CONFIG_FILE + ' and edit it')
    return parser

async def notifications(msg):

    # Returns True when Discord accepted the message so callers only mark a
    # delegate as notified after a successful delivery (failed ones retry next run)
    payload = {'avatar_url': AVATAR, 'content': msg + (' <@' + discord_mention + '>' if discord_mention else '')}

    try:
        async with http.post(discord_webhook, json=payload, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status in (200, 204):
                return True
            print('Discord webhook failed: HTTP ' + str(resp.status), file=sys.stderr)

    except Exception as e:
        print('Discord webhook failed: ' + type(e).__name__, file=sys.stderr)

    return False

async def heartbeat():

    # Optional dead man's switch (healthchecks.io style): pinged after every completed run
    if heartbeat_url == '':
        return

    try:
        async with http.get(heartbeat_url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status >= 400:
                print('Heartbeat failed: HTTP ' + str(resp.status), file=sys.stderr)

    except Exception as e:
        print('Heartbeat failed: ' + type(e).__name__, file=sys.stderr)

async def api_call(url,body=None):

    # GET, or POST when there is a JSON body. Returns the parsed JSON or raises ApiError.
    # Retries transient failures with a growing delay: timeouts, connection errors, 500, 429 and bad JSON
    # use API_ATTEMPTS; gateway errors (502/503/504) are retried quickly on their own schedule (GATEWAY_DELAYS).
    reason = ''
    status = None
    attempts = 0 # tries counted against API_ATTEMPTS
    gateway = 0 # gateway retries used
    delay = 0

    while True:
        if time.monotonic() + delay > started + RUN_DEADLINE:
            raise ApiError((reason + ', ' if reason else '') + 'out of time', status)
        if delay:
            await asyncio.sleep(delay)

        status = None
        retry_after = None

        try:
            async with http.request('GET' if body is None else 'POST', url, json=body) as resp:
                status = resp.status
                if status == 200:
                    return await resp.json()
                reason = 'HTTP ' + str(status)
                if status == 429:
                    try:
                        retry_after = float(resp.headers.get('Retry-After', ''))
                    except ValueError:
                        pass

        except asyncio.TimeoutError:
            reason = 'timeout'

        except Exception as e:
            reason = type(e).__name__

        if status is not None and 400 <= status < 500 and status != 429:
            raise ApiError(reason, status) # other client errors (e.g. 404) won't fix themselves

        if status in (502, 503, 504) and gateway < len(GATEWAY_DELAYS):
            delay = GATEWAY_DELAYS[gateway]
            gateway += 1
            continue

        attempts += 1
        if attempts >= API_ATTEMPTS:
            raise ApiError(reason, status)

        delay = API_RETRY_DELAY * attempts
        if retry_after is not None:
            if retry_after > MAX_RETRY_AFTER:
                raise ApiError(reason + ', retry after ' + str(round(retry_after)) + 's', status)
            delay = max(retry_after, delay)

def read_json(path):

    if os.path.exists(path):
        try:
            with open(path, 'r') as file:
                data = json.load(file)
            if isinstance(data, dict):
                return data
            print('Could not read ' + path + ', starting fresh: unexpected content', file=sys.stderr)
        except (OSError, ValueError) as e:
            print('Could not read ' + path + ', starting fresh: ' + type(e).__name__, file=sys.stderr)

    return {}

def write_json(path,data):

    # Write to a temp file and swap it in, so readers never see a partial file
    tmp = path + '.tmp'
    with open(tmp, 'w') as file:
        json.dump(data, file)
    os.replace(tmp, path)

def ago(timestamp):

    if timestamp is None:
        return 'never'

    mins = max(0, round((time.time() - timestamp)/60))

    if mins >= 1440:
        value, unit = mins // 1440, 'day'
    elif mins >= 60:
        value, unit = mins // 60, 'hour'
    else:
        value, unit = mins, 'minute'

    return str(value) + ' ' + unit + ('' if value == 1 else 's') + ' ago'

# Networks: check() returns a delegate's rank, last_block (unix time), state and missed.
# The state is 'out' (no seat), 'missing' (had a turn since its last block and missed it) or 'healthy'.
# Missed is the number of turns missed in the last MISSED_SECS, or None without a turn in that time.
class RoundNetwork:

    # Shared by the networks whose rounds are a number of blocks, not of time slots. Every seated delegate gets
    # at least one turn per round, so a completed round without a block of a seated delegate is a missed one.
    # These APIs don't count missed turns, so missed is the number of such rounds among the completed ones that
    # take MISSED_SECS. It can be low when a delegate gets a second turn in a round in which others missed theirs.
    # Subclasses have round_of(), prepare() and load_delegate(), and say where a delegate's blocks are.
    def __init__(self,url,info,cache):
        self.url = url
        self.info = info
        self.window = math.ceil(MISSED_SECS / (info['seats'] * info['block_time']))
        self.rounds = cache.setdefault('rounds', {}) # round number (text, as in the JSON file) -> key in members
        self.members = cache.setdefault('members', {}) # key -> member ids; most rounds have the same ones
        self.blocks = cache.setdefault('blocks', {}) # delegate -> [height, unix time] of its blocks, newest first
        self.current = None

    def set_round(self,number,members):
        members = sorted(members)
        key = hashlib.sha256(' '.join(members).encode()).hexdigest()[:16]
        self.members[key] = members
        self.rounds[str(number)] = key

    def prune(self,oldest):
        for number in list(self.rounds):
            if int(number) < oldest:
                del self.rounds[number]
        for key in set(self.members) - set(self.rounds.values()):
            del self.members[key]

    def seated(self,number,member):
        # True, False, or None when the members of the round are not known (yet)
        key = self.rounds.get(str(number))
        return None if key is None else member in self.members[key]

    async def load_members(self,numbers):
        pass

    async def load_blocks(self,delegate):
        # Requests the newest blocks, and all of the window when those don't connect to the cached ones
        path = self.url + self.BLOCKS.format(quote(delegate)) + '?limit='
        first = self.current - self.window
        cached = self.blocks.get(delegate, [])
        blocks = [self.read_block(block) for block in (await api_call(path + str(NEWEST)))['data']]

        if len(blocks) == NEWEST and self.round_of(blocks[-1][0]) >= first and not (cached and cached[0][0] >= blocks[-1][0]):
            blocks, page, more = [], 1, True
            while more:
                data = [self.read_block(block) for block in (await api_call(path + str(PAGE) + '&page=' + str(page)))['data']]
                blocks += data
                page += 1
                more = len(data) == PAGE and self.round_of(data[-1][0]) >= first
        elif blocks:
            blocks += [block for block in cached if block[0] < blocks[-1][0]]

        self.blocks[delegate] = [block for block in blocks if self.round_of(block[0]) >= first] or blocks[:1]
        return self.blocks[delegate]

    async def check(self,delegate):
        (member, rank), blocks = await asyncio.gather(self.load_delegate(quote(delegate)), self.load_blocks(delegate))
        forged = set(self.round_of(height) for height, _ in blocks)
        window = range(max(1, self.current - self.window), self.current)
        gaps = [number for number in window if number not in forged]

        await self.load_members(gaps)

        seated = self.seated(self.current, member)
        by_rank = seated is None
        if by_rank:
            seated = rank is not None and rank <= self.info['seats'] # the round's members could not be loaded

        if not seated:
            state = 'out'
        elif self.current - 1 in gaps and self.current not in forged and self.seated(self.current - 1, member) is not False:
            state = 'missing'
        else:
            state = 'healthy'

        # Rounds whose members are still to be loaded are left out, unless this API has no round members at all
        missed = sum(self.seated(number, member) is True or by_rank for number in gaps)

        return {'rank': rank, 'last_block': blocks[0][1] if blocks else None, 'state': state,
            'missed': missed if missed or len(gaps) < len(window) else None}

class CoreNetwork(RoundNetwork):

    # ARK Core v2+ and its forks
    BLOCKS = '/delegates/{}/blocks'

    @staticmethod
    async def load_info(url,configuration):
        crypto = (await api_call(url + '/node/configuration/crypto'))['data']

        # A milestone can change the number of delegates and with it the size of the rounds, so keep
        # [first block, round number, size] for every stretch of rounds of the same size
        sizes = []
        for milestone in sorted(crypto['milestones'], key=lambda m: m['height']):
            size = milestone.get('activeDelegates')
            if not size:
                continue
            if not sizes:
                sizes.append([1, 1, size])
            elif size != sizes[-1][2]:
                height, number, previous = sizes[-1]
                sizes.append([milestone['height'], number + (milestone['height'] - height) // previous, size])

        return {'network': crypto['network']['name'], 'token': configuration['token'],
            'seats': configuration['constants']['activeDelegates'],
            'block_time': configuration['constants']['blocktime'], 'sizes': sizes}

    def round_of(self,height):
        sizes = self.info['sizes']
        start, number, size = sizes[bisect_right([entry[0] for entry in sizes], height) - 1]
        return number + (height - start) // size

    async def prepare(self):
        self.lock = asyncio.Lock()
        self.fetches = ROUND_FETCHES
        status = await api_call(self.url + '/node/status')
        self.current = self.round_of(max(1, status['data']['now'] - SETTLE_BLOCKS))
        self.prune(self.current - self.window)

        if str(self.current) not in self.rounds:
            try:
                await self.load_round(self.current)
            except ApiError as e:
                print('Round ' + str(self.current) + ' could not be loaded (' + str(e) + '), going by rank', file=sys.stderr)

    async def load_round(self,number):
        data = await api_call(self.url + '/rounds/' + str(number) + '/delegates')
        self.set_round(number, [entry['publicKey'] for entry in data['data']])

    async def load_members(self,numbers):
        # Only needed to tell a missed round from one without a seat. The lock keeps delegates with the same
        # gaps from loading them twice; rounds that could not be loaded are tried again in the next run.
        async with self.lock:
            wanted = sorted((number for number in numbers if str(number) not in self.rounds), reverse=True)[:self.fetches]
            self.fetches -= len(wanted)
            await asyncio.gather(*(self.load_round(number) for number in wanted), return_exceptions=True)

    async def load_delegate(self,delegate):
        info = (await api_call(self.url + '/delegates/' + delegate))['data']
        return info['publicKey'], info.get('rank')

    @staticmethod
    def read_block(block):
        return [block['height'], block['timestamp']['unix']]

class MainsailNetwork(RoundNetwork):

    # The API lists every round with its first block and its validators, so round sizes don't matter here
    BLOCKS = '/validators/{}/blocks'

    @staticmethod
    async def load_info(url,configuration):
        crypto = (await api_call(url + '/node/configuration/crypto'))['data']
        constants = configuration['constants']
        return {'network': crypto['network']['name'], 'token': configuration['token'],
            'seats': constants['roundValidators'], 'block_time': constants['timeouts']['blockTime'] / 1000}

    def __init__(self,url,info,cache):
        super().__init__(url, info, cache)
        self.starts = cache.setdefault('starts', {}) # round number (text) -> its first block

    def round_of(self,height):
        # 0 for blocks older than the known rounds
        index = bisect_right(self.heights, height)
        return self.numbers[index - 1] if index else 0

    async def load_rounds(self,count,page=1):
        data = await api_call(self.url + '/rounds?limit=' + str(count) + '&page=' + str(page))
        return dict((entry['round'], entry) for entry in data['data'])

    async def prepare(self):
        status, rounds = await asyncio.gather(api_call(self.url + '/node/status'), self.load_rounds(3))
        newest = max(int(number) for number in rounds)
        oldest = str(min(int(number) for number in rounds))
        # One round more than missed covers, because the newest one is not used until it has settled
        wanted = range(max(1, newest - self.window - 1), newest + 1)

        # Load all of them when the newest rounds don't continue the cached ones (first run, long pause, chain reset)
        if self.starts.get(oldest) != int(rounds[oldest]['roundHeight']) or any(str(number) not in self.starts and str(number) not in rounds for number in wanted):
            for known in (self.rounds, self.starts, self.blocks):
                known.clear()
            pages = range(1, math.ceil((len(wanted) + 1) / PAGE) + 1) # + 1 in case a round starts in between
            for page in await asyncio.gather(*(self.load_rounds(PAGE, page) for page in pages)):
                rounds.update(page)

        for number, entry in rounds.items():
            self.starts[number] = int(entry['roundHeight'])
            self.set_round(number, [address.lower() for address in entry['validators']])

        self.prune(wanted[0])
        for number in set(self.starts) - set(self.rounds):
            del self.starts[number]

        self.numbers = sorted(int(number) for number in self.starts)
        self.heights = [self.starts[str(number)] for number in self.numbers]
        self.current = self.round_of(status['data']['now'] - SETTLE_BLOCKS)

    async def load_delegate(self,delegate):
        info = (await api_call(self.url + '/validators/' + delegate))['data']
        return info['address'].lower(), info['attributes'].get('validatorRank')

    @staticmethod
    def read_block(block):
        return [block['number'], int(block['timestamp']) // 1000]

class IceRootNetwork:

    # Rounds are time slots, one per seated validator, and the indexer counts the forged and the missed ones
    @staticmethod
    async def load_info(url):
        identifier = (await api_call(url + '/network/list', {}))['network_identifiers'][0]
        configuration = await api_call(url + '/network/configuration', {'network_identifier': identifier})
        milestone = configuration['milestone']
        return {'network': configuration['network'], 'token': configuration['token']['symbol'], 'identifier': identifier,
            'round_time': milestone['activeValidators'] * milestone['blockTime']}

    def __init__(self,url,info,cache):
        self.relay = url
        self.indexer = url[:-len('/api')] + '/indexer/api'
        self.info = info

    async def prepare(self):
        pass

    async def check(self,delegate):
        body = {'network_identifier': self.info['identifier'], 'validator_identifier': {'name': delegate}}
        day = dict(body, limit=1, min_time_ms=int((time.time() - MISSED_SECS) * 1000)) # newest first
        info, forged, missed = await asyncio.gather(
            api_call(self.relay + '/finality/validator', body),
            api_call(self.indexer + '/search/blocks', day),
            api_call(self.indexer + '/search/missed-slots', day))

        blocks = forged['blocks']
        if not blocks:
            blocks = (await api_call(self.indexer + '/search/blocks', dict(body, limit=1)))['blocks']

        last_block = blocks[0]['timestamp'] if blocks else None
        last_miss = missed['missed_slots'][0]['time_ms'] if missed['missed_slots'] else 0

        # Two turns are less than two rounds apart, so an older miss is from before the validator last lost its seat
        if not info['seated']:
            state = 'out'
        elif last_miss > max(last_block or 0, missed['timestamp'] - 3 * self.info['round_time'] * 1000):
            state = 'missing'
        else:
            state = 'healthy'

        return {'rank': info['ranking_rank'], 'last_block': last_block // 1000 if blocks else None, 'state': state,
            'missed': missed['total_count'] if missed['total_count'] or forged['total_count'] else None}

KINDS = {'core': CoreNetwork, 'mainsail': MainsailNetwork, 'iceroot': IceRootNetwork}

async def load_info(url):

    # Works out what kind of network the API belongs to and reads its parameters
    try:
        configuration = (await api_call(url + '/node/configuration'))['data']
    except ApiError as e:
        if e.status not in (404, 405):
            raise
        return dict(await IceRootNetwork.load_info(url), kind='iceroot')

    kind = 'mainsail' if 'roundValidators' in configuration['constants'] else 'core'
    return dict(await KINDS[kind].load_info(url, configuration), kind=kind)

async def open_network(name):

    url = nodes.get(name, '').rstrip('/')
    if url == '':
        raise ApiError('no API address, add it to [nodes] in ' + CONFIG_FILE)

    if cache.get(name, {}).get('url') != url:
        cache[name] = {'url': url}
    entry = cache[name]
    for delegate in set(entry.get('blocks', {})) - set(delegates[name]):
        del entry['blocks'][delegate]

    if time.time() - entry.get('read_at', 0) > INFO_REFRESH:
        try:
            entry['info'] = await load_info(url)
            entry['read_at'] = int(time.time())
        except Exception:
            if 'info' not in entry: # otherwise the last known parameters will do until the next run
                raise

    network = KINDS[entry['info']['kind']](url, entry['info'], entry)
    await network.prepare()
    return network

def failure_reason(e):

    return str(e) if isinstance(e, ApiError) else 'unexpected ' + type(e).__name__ + ': ' + str(e)

async def check_delegate(name,network,delegate):

    # Raw values only - the dashboard formats them (ages are computed live in the browser)
    record = {'network': name, 'delegate': delegate, 'rank': None, 'forging': None, 'last_block': None, 'state': 'error', 'missed': None}
    prefix = 'Network: ' + name + ' | Delegate: ' + delegate + ' | '

    # One malformed response must not take down the checks for every other delegate
    try:
        if isinstance(network, Exception):
            raise network
        record.update(await network.check(delegate))
    except Exception as e:
        reason = failure_reason(e)
        if getattr(e, 'status', None) == 404 and not isinstance(network, Exception):
            reason += ', is the name right?'
        print(prefix + 'State: error | ' + reason, file=sys.stderr)
        return record

    record['forging'] = record['state'] != 'out'
    print(prefix + 'Rank: ' + str(record['rank'] or '-') + ' | Forging: ' + ('yes' if record['forging'] else 'no') + ' | Last Block: ' + ago(record['last_block']) + ' | State: ' + record['state'] + ' | Missed: ' + ('-' if record['missed'] is None else str(record['missed'])))

    return record

async def check_network(name):

    # What the delegates share is loaded once per network; if that fails, they all get the same error
    try:
        network = await open_network(name)
    except Exception as e:
        network = e

    return await asyncio.gather(*(check_delegate(name,network,delegate) for delegate in delegates[name]))

async def update_alerts(network,delegate,state):

    # savedState: 'clean' = no open alert, 'dirty' = alert sent and not yet recovered
    key = network + '|' + delegate
    failures[key] = failures.get(key, 0) + 1 if state == 'error' else 0
    current = savedState[network][delegate]
    prefix = network + ' delegate ' + delegate + ' '
    notify = discord_webhook != '' and not network.lower().startswith(discord_quiet)

    if state == 'healthy':
        if current == 'dirty' and (not notify or await notifications(prefix + 'recovered!')):
            savedState[network][delegate] = 'clean'
        return

    if state == 'out':
        msg = 'not forging!'
    elif state == 'missing':
        msg = 'missed a block!'
    elif state == 'error' and failures[key] >= ERROR_ALERT_AFTER:
        msg = 'API check failing!'
    else:
        return

    if notify and current == 'clean' and await notifications(prefix + msg):
        savedState[network][delegate] = 'dirty'

async def main():

    global http
    before = json.dumps(cache)

    async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=API_TIMEOUT),
            connector=aiohttp.TCPConnector(limit_per_host=CONNECTIONS),
            headers={'User-Agent': 'delegate-check'}) as http:

        results = [record for records in await asyncio.gather(*(check_network(name) for name in delegates)) for record in records]
        results.sort(key=lambda r: (r['network'], r['delegate']))

        for record in results:
            await update_alerts(record['network'],record['delegate'],record['state'])

        # What the dashboard needs for the price chips
        networks = dict((name, {'token': cache[name]['info']['token'], 'mainnet': cache[name]['info']['network'] == 'mainnet'})
            for name in delegates if 'info' in cache.get(name, {}))

        write_json('web/status.json', {'updated_at': int(time.time()), 'networks': networks, 'delegates': results})
        write_json('state.json', savedState)
        if json.dumps(cache) != before:
            write_json(CACHE_FILE, cache)

        await heartbeat()

# Local configuration
settings = read_config()
delegates = dict((network, names(value)) for network, value in settings['delegates'].items())
nodes = dict(NODES, **(settings['nodes'] if settings.has_section('nodes') else {}))
discord_webhook = settings.get('discord', 'webhook', fallback='').strip()
discord_mention = settings.get('discord', 'mention', fallback='').strip()
discord_quiet = tuple(names(settings.get('discord', 'quiet', fallback='t, d').lower())) # beginnings of network names
heartbeat_url = settings.get('heartbeat', 'url', fallback='').strip()

# Load the saved state and fill in new delegates
cache = read_json(CACHE_FILE)
savedState = read_json('state.json')
failures = savedState.setdefault('_failures', {})

for network in delegates:
    for delegate in delegates[network]:
        savedState.setdefault(network, {}).setdefault(delegate, 'clean')

# Async Loop
started = time.monotonic()
asyncio.run(main())
