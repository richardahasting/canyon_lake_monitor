import logging
import logging.handlers
from flask import Flask, jsonify, render_template, request, abort
from canyon_lake_data import CanyonLakeMonitor
from bot_detector import detect_bot
from data_cache import DataCache
import os
import json
import threading
from datetime import datetime, timedelta
import ipaddress

# Configure logging: INFO+ to app.log, WARNING+ to stderr
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(name)s: %(message)s',
    handlers=[
        logging.FileHandler('app.log'),
        logging.StreamHandler(),
    ]
)
logger = logging.getLogger(__name__)

app = Flask(__name__)
monitor = CanyonLakeMonitor()

# Hit counter configuration
HITS_FILE = 'hits.json'
hits_lock = threading.Lock()

def client_ip():
    """Client IP, honoring X-Forwarded-For from the nginx proxy."""
    ip_address = request.headers.get('X-Forwarded-For', request.remote_addr)
    if ip_address and ',' in ip_address:
        ip_address = ip_address.split(',')[0].strip()
    return ip_address

# Analytics access control
ALLOWED_ANALYTICS_IPS = [
    '69.166.66.114',
    '127.0.0.1',
    '192.168.0.0/24'  # 192.168.0.* range
]

def is_ip_allowed(ip_str):
    """Check if IP address is allowed to access analytics"""
    try:
        ip = ipaddress.ip_address(ip_str)
        for allowed in ALLOWED_ANALYTICS_IPS:
            if '/' in allowed:
                # It's a network range
                if ip in ipaddress.ip_network(allowed, strict=False):
                    return True
            else:
                # It's a single IP
                if str(ip) == allowed:
                    return True
        return False
    except ValueError:
        return False

def load_hits():
    """Load hit counter from file"""
    try:
        with hits_lock:
            if os.path.exists(HITS_FILE):
                with open(HITS_FILE, 'r') as f:
                    data = json.load(f)
                    # Ensure new fields exist for backward compatibility
                    if 'unique_ips' not in data:
                        data['unique_ips'] = []
                    if 'recent_hits' not in data:
                        data['recent_hits'] = []
                    # New: permanent tracking of all unique visitors
                    if 'all_time_human_ips' not in data:
                        data['all_time_human_ips'] = {}  # {ip: first_seen_timestamp}
                    if 'all_time_bot_ips' not in data:
                        data['all_time_bot_ips'] = {}  # {ip: first_seen_timestamp}
                    return data
            return {'total': 0, 'routes': {}, 'first_hit': None, 'last_hit': None,
                    'unique_ips': [], 'recent_hits': [],
                    'all_time_human_ips': {}, 'all_time_bot_ips': {}}
    except Exception as e:
        logger.error("Error loading hits from %s: %s", HITS_FILE, e)
        return {'total': 0, 'routes': {}, 'first_hit': None, 'last_hit': None,
                'unique_ips': [], 'recent_hits': [],
                'all_time_human_ips': {}, 'all_time_bot_ips': {}}

def save_hits(hits_data):
    """Save hit counter to file"""
    try:
        with hits_lock:
            with open(HITS_FILE, 'w') as f:
                json.dump(hits_data, f, indent=2)
    except Exception as e:
        logger.error("Error saving hits to %s: %s", HITS_FILE, e)

def increment_hit_counter(route, ip_address, user_agent=None):
    """
    Increment hit counter for a specific route and track IP with bot detection.

    Args:
        route: The URL route being accessed
        ip_address: The client IP address
        user_agent: The User-Agent header (optional for backward compatibility)
    """
    hits_data = load_hits()
    hits_data['total'] = hits_data.get('total', 0) + 1

    if route not in hits_data['routes']:
        hits_data['routes'][route] = 0
    hits_data['routes'][route] += 1

    now = datetime.now().isoformat()
    if not hits_data.get('first_hit'):
        hits_data['first_hit'] = now
    hits_data['last_hit'] = now

    # Detect if this is a bot
    bot_info = detect_bot(user_agent) if user_agent else {'is_bot': False, 'category': None, 'matched_pattern': None}

    # Track unique IPs (separate for humans and bots)
    if ip_address not in hits_data['unique_ips']:
        hits_data['unique_ips'].append(ip_address)

    # Track all-time unique visitors permanently (separate humans and bots)
    if bot_info['is_bot']:
        if ip_address not in hits_data['all_time_bot_ips']:
            hits_data['all_time_bot_ips'][ip_address] = now
    else:
        if ip_address not in hits_data['all_time_human_ips']:
            hits_data['all_time_human_ips'][ip_address] = now

    # Add to recent hits (keep last 100)
    hit_record = {
        'timestamp': now,
        'route': route,
        'ip': ip_address,
        'user_agent': user_agent or 'unknown',
        'is_bot': bot_info['is_bot'],
        'bot_category': bot_info['category'],
        'bot_pattern': bot_info['matched_pattern']
    }
    hits_data['recent_hits'].append(hit_record)

    # Keep only the last 100 hits
    if len(hits_data['recent_hits']) > 100:
        hits_data['recent_hits'] = hits_data['recent_hits'][-100:]

    save_hits(hits_data)

@app.after_request
def add_security_headers(response):
    """Add security headers to all responses"""
    # Content Security Policy - allow inline scripts/styles for Chart.js and
    # our site; feedback.hastingtx.org hosts the shared feedback widget
    # (script + submission endpoint); blob: lets its screenshot preview render;
    # the Google Fonts pair is what the templates' <link> tags actually load.
    response.headers['Content-Security-Policy'] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net "
        "https://feedback.hastingtx.org; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "img-src 'self' data: blob: https:; "
        "font-src 'self' data: https://fonts.gstatic.com; "
        "connect-src 'self' https://waterservices.usgs.gov https://api.weather.gov "
        "https://feedback.hastingtx.org; "
        "frame-ancestors 'none';"
    )
    # Prevent clickjacking
    response.headers['X-Frame-Options'] = 'DENY'
    # Prevent MIME type sniffing
    response.headers['X-Content-Type-Options'] = 'nosniff'
    # Enforce HTTPS (when deployed with HTTPS)
    response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    # Control referrer information
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    # XSS protection (legacy browsers)
    response.headers['X-XSS-Protection'] = '1; mode=block'

    return response

@app.before_request
def track_hits():
    """Track page hits for main routes with bot detection"""
    if request.endpoint in ['index', 'chart']:
        # Get IP address, handle proxy forwarding
        ip_address = request.headers.get('X-Forwarded-For', request.remote_addr)
        if ip_address and ',' in ip_address:
            # X-Forwarded-For can contain multiple IPs, take the first one
            ip_address = ip_address.split(',')[0].strip()

        # Get User-Agent for bot detection
        user_agent = request.headers.get('User-Agent', '')

        increment_hit_counter(request.path, ip_address, user_agent)

@app.route('/')
def index():
    # Check if current IP can access analytics
    ip_address = request.headers.get('X-Forwarded-For', request.remote_addr)
    if ip_address and ',' in ip_address:
        ip_address = ip_address.split(',')[0].strip()
    show_analytics = is_ip_allowed(ip_address)
    return render_template('index.html', show_analytics=show_analytics)

@app.route('/chart')
def chart():
    # Check if current IP can access analytics
    ip_address = request.headers.get('X-Forwarded-For', request.remote_addr)
    if ip_address and ',' in ip_address:
        ip_address = ip_address.split(',')[0].strip()
    show_analytics = is_ip_allowed(ip_address)
    return render_template('chart.html', show_analytics=show_analytics)

@app.route('/analytics')
def analytics():
    # Get client IP address
    ip_address = request.headers.get('X-Forwarded-For', request.remote_addr)
    if ip_address and ',' in ip_address:
        # X-Forwarded-For can contain multiple IPs, take the first one
        ip_address = ip_address.split(',')[0].strip()

    # Check if IP is allowed
    if not is_ip_allowed(ip_address):
        abort(403)  # Forbidden

    return render_template('analytics.html')

@app.route('/community-info')
def community_info():
    return render_template('community-info.html')

@app.route('/about')
def about():
    return render_template('about.html')

@app.route('/contact')
def contact():
    return render_template('contact.html')

@app.route('/privacy')
def privacy():
    return render_template('privacy.html')

# Chart ranges offered by /chart (issue #11). Restricting to a fixed set
# keeps the USGS query load predictable and the parameter un-abusable.
ALLOWED_HISTORY_DAYS = {30, 90, 365}
# The instantaneous-values (iv) flow endpoint returns ~96 readings/day, so a
# year would be ~35k points per request; cap the flow series at 90 days.
MAX_FLOW_DAYS = 90

def _history_loader(days):
    return lambda: (monitor.fetch_historical_data(days) or {}).get('lake_data')

def _flow_loader(days):
    return lambda: monitor.fetch_river_flow_12hr(days)

# Every USGS series the site shows, refetched hourly (issue #28). Ordered so
# that after a restart the front page's data is ready first.
usgs_cache = DataCache({
    'elevation': lambda: monitor.fetch_current_elevation(),
    'river': lambda: monitor.fetch_current_river_flow(),
    **{('history', d): _history_loader(d) for d in sorted(ALLOWED_HISTORY_DAYS)},
    **{('flow', d): _flow_loader(d)
       for d in sorted({min(d, MAX_FLOW_DAYS) for d in ALLOWED_HISTORY_DAYS})},
})

@app.route('/api/status')
def get_status():
    elevation, fetched_at = usgs_cache.get('elevation')
    if elevation is None:
        return jsonify({
            'status': 'error',
            'message': 'Unable to fetch data from USGS'
        })
    river, _ = usgs_cache.get('river')
    return jsonify(monitor.build_lake_status(
        elevation, river, datetime.fromtimestamp(fetched_at)))

def requested_days(default=30):
    try:
        days = int(request.args.get('days', default))
    except (TypeError, ValueError):
        return default
    return days if days in ALLOWED_HISTORY_DAYS else default

@app.route('/api/history')
def get_history():
    lake_data, _ = usgs_cache.get(('history', requested_days()))
    if lake_data:
        return jsonify({
            'status': 'success',
            'data': lake_data
        })
    else:
        return jsonify({
            'status': 'error',
            'message': 'Unable to fetch historical data'
        })

@app.route('/api/flow-12hr')
def get_flow_12hr():
    flow_data, _ = usgs_cache.get(('flow', min(requested_days(), MAX_FLOW_DAYS)))
    if flow_data:
        return jsonify({
            'status': 'success',
            'data': flow_data
        })
    else:
        return jsonify({
            'status': 'error',
            'message': 'Unable to fetch flow data'
        })

@app.route('/api/stats')
def get_stats():
    """
    Get hit counter statistics with bot vs human separation.

    Returns comprehensive analytics including:
    - Total hits (all, human, bot)
    - Unique visitors by time period (24h, 7d, all-time)
    - Bot category breakdown
    - Recent hits with bot classification
    """
    hits_data = load_hits()

    # Calculate unique visitors for different time periods
    now = datetime.now()
    twenty_four_hours_ago = now - timedelta(hours=24)
    seven_days_ago = now - timedelta(days=7)

    # Separate tracking for humans and bots
    unique_humans_24h = set()
    unique_humans_7d = set()
    unique_bots_24h = set()
    unique_bots_7d = set()

    # Bot category counters
    bot_categories = {}
    bot_categories_24h = {}
    bot_categories_7d = {}

    # Hit counters
    human_hits = 0
    bot_hits = 0

    # Process recent hits for time-limited stats (24h, 7d) and bot categories
    for hit in hits_data.get('recent_hits', []):
        try:
            hit_time = datetime.fromisoformat(hit['timestamp'])
            ip = hit['ip']
            is_bot = hit.get('is_bot', False)
            bot_category = hit.get('bot_category', None)

            # Count total hits by type
            if is_bot:
                bot_hits += 1
            else:
                human_hits += 1

            # Track unique IPs by type and time period (only for 24h and 7d)
            if is_bot:
                if bot_category:
                    bot_categories[bot_category] = bot_categories.get(bot_category, 0) + 1

                if hit_time >= twenty_four_hours_ago:
                    unique_bots_24h.add(ip)
                    if bot_category:
                        bot_categories_24h[bot_category] = bot_categories_24h.get(bot_category, 0) + 1

                if hit_time >= seven_days_ago:
                    unique_bots_7d.add(ip)
                    if bot_category:
                        bot_categories_7d[bot_category] = bot_categories_7d.get(bot_category, 0) + 1
            else:
                if hit_time >= twenty_four_hours_ago:
                    unique_humans_24h.add(ip)

                if hit_time >= seven_days_ago:
                    unique_humans_7d.add(ip)

        except (ValueError, KeyError) as e:
            logger.warning("Error processing hit record: %s", e)
            continue

    # All-time counts come from permanent tracking (not limited to recent_hits)
    unique_humans_all = len(hits_data.get('all_time_human_ips', {}))
    unique_bots_all = len(hits_data.get('all_time_bot_ips', {}))

    # Build comprehensive response
    response = {
        'status': 'success',
        'stats': {
            # Legacy fields for backward compatibility
            'total': hits_data.get('total', 0),
            'routes': hits_data.get('routes', {}),
            'first_hit': hits_data.get('first_hit'),
            'last_hit': hits_data.get('last_hit'),
            'unique_ips': hits_data.get('unique_ips', []),
            'recent_hits': hits_data.get('recent_hits', []),

            # New: Hit counts by type
            'human_hits': human_hits,
            'bot_hits': bot_hits,

            # New: Unique visitors - Humans only
            'unique_humans_24h': len(unique_humans_24h),
            'unique_humans_7d': len(unique_humans_7d),
            'unique_humans_all': unique_humans_all,  # Already a count from permanent tracking

            # New: Unique visitors - Bots only
            'unique_bots_24h': len(unique_bots_24h),
            'unique_bots_7d': len(unique_bots_7d),
            'unique_bots_all': unique_bots_all,  # Already a count from permanent tracking

            # New: Bot category breakdown
            'bot_categories': bot_categories,
            'bot_categories_24h': bot_categories_24h,
            'bot_categories_7d': bot_categories_7d,

            # Legacy: Combined unique visitors (kept for backward compatibility)
            'unique_visitors_24h': len(unique_humans_24h) + len(unique_bots_24h),
            'unique_visitors_7d': len(unique_humans_7d) + len(unique_bots_7d),
        }
    }

    return jsonify(response)

@app.route('/api/environment')
def get_environment():
    """Get environmental data: weather, moon phase, and day/night status"""
    env_data = monitor.get_environment_data()
    return jsonify(env_data)

@app.route('/robots.txt')
def robots_txt():
    """Serve robots.txt for search engine crawlers"""
    from flask import send_from_directory
    return send_from_directory('static', 'robots.txt', mimetype='text/plain')

@app.route('/sitemap.xml')
def sitemap_xml():
    """Serve sitemap.xml for search engines"""
    from flask import send_from_directory
    return send_from_directory('static', 'sitemap.xml', mimetype='application/xml')

if __name__ == '__main__':
    # Create templates directory if it doesn't exist
    os.makedirs('templates', exist_ok=True)
    usgs_cache.start()
    app.run(debug=False, host='0.0.0.0', port=8081)