import csv
import hmac
import os
import secrets
import socket
import sys
import time
import webbrowser
import yaml
import json
import threading
import subprocess
import urllib.request
import urllib.error
from urllib.parse import urlparse
from flask import Flask, render_template, request, redirect, url_for, jsonify, send_from_directory, send_file
from datetime import datetime

try:
    from app.defaults import DEFAULT_SEEDS, DEFAULT_GEMINI_MODEL, validate_local_llm_url
except ImportError:
    from defaults import DEFAULT_SEEDS, DEFAULT_GEMINI_MODEL, validate_local_llm_url

try:
    from app.backup_restore import create_backup_zip, restore_backup_zip
except ImportError:
    from backup_restore import create_backup_zip, restore_backup_zip

# Determine absolute path to static folder
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, 'static')
print(f"DEBUG: Static Directory is: {STATIC_DIR}")
TEMPLATE_DIR = os.path.join(BASE_DIR, 'templates')

app = Flask(__name__, template_folder=TEMPLATE_DIR, static_folder=STATIC_DIR, static_url_path='/static')
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0
app.secret_key = os.urandom(32)
CSRF_TOKEN = secrets.token_urlsafe(32)

ALLOWED_LOCAL_HOSTS = {'127.0.0.1', 'localhost', '[::1]', '::1'}


def _extract_host(host_header):
    if not host_header:
        return ''
    cleaned = host_header.strip().lower()
    if cleaned.startswith('['):
        end_idx = cleaned.find(']')
        return cleaned[:end_idx + 1] if end_idx != -1 else cleaned
    return cleaned.split(':', 1)[0]


@app.context_processor
def inject_csrf_token():
    return {'csrf_token': CSRF_TOKEN}


@app.before_request
def enforce_local_csrf_and_origin():
    if request.method not in ('POST', 'PUT', 'DELETE', 'PATCH'):
        return None

    req_host = _extract_host(request.host)
    if req_host not in ALLOWED_LOCAL_HOSTS:
        return jsonify({'status': 'error', 'error': 'Untrusted Host header'}), 403

    sec_fetch_site = (request.headers.get('Sec-Fetch-Site') or '').strip().lower()
    if sec_fetch_site == 'cross-site':
        return jsonify({'status': 'error', 'error': 'Cross-origin request blocked'}), 403

    origin = request.headers.get('Origin')
    if origin:
        if origin.strip().lower() == 'null':
            if sec_fetch_site != 'same-origin':
                return jsonify({'status': 'error', 'error': 'Cross-origin request blocked'}), 403
        else:
            origin_host = (urlparse(origin).hostname or '').lower()
            if origin_host not in ('127.0.0.1', 'localhost', '::1'):
                return jsonify({'status': 'error', 'error': 'Cross-origin request blocked'}), 403
    else:
        referer = request.headers.get('Referer')
        if referer:
            ref_host = (urlparse(referer).hostname or '').lower()
            if ref_host not in ('127.0.0.1', 'localhost', '::1'):
                return jsonify({'status': 'error', 'error': 'Cross-origin referer blocked'}), 403

    token = request.headers.get('X-CSRF-Token') or request.form.get('csrf_token') or ''
    if not hmac.compare_digest(str(token), CSRF_TOKEN):
        return jsonify({'status': 'error', 'error': 'Invalid or missing CSRF token'}), 403
    return None


@app.after_request
def add_header(response):
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    return response

import logging
log = logging.getLogger('werkzeug')
log.setLevel(logging.ERROR)
app.logger.setLevel(logging.ERROR)

# Suppress Click/Flask cli output
import click
def secho(text, file=None, nl=None, err=None, color=None, **styles):
    pass
def echo(text, file=None, nl=None, err=None, color=None, **styles):
    pass
click.echo = echo
click.secho = secho


# Global flags

DASHBOARD_PROCESS = None
NAG_ACCEPTED = False

# Project Root
PROJECT_ROOT = os.path.dirname(BASE_DIR)
CONFIG_DIR = os.path.join(PROJECT_ROOT, 'config')
if not os.path.exists(CONFIG_DIR): os.makedirs(CONFIG_DIR)

STATE_FILE = os.path.join(CONFIG_DIR, '.config_state.json')
SIGNAL_FILE = os.path.join(CONFIG_DIR, '.config_complete')
GEMINI_CONFIG = os.path.join(CONFIG_DIR, 'gemini_config.yaml')
JOB_CONFIG = os.path.join(CONFIG_DIR, 'config.yaml')
SECRETS_CONFIG = os.path.join(CONFIG_DIR, 'secrets.yaml')
BIO_CONFIG = os.path.join(CONFIG_DIR, 'bio_config.yaml')
README_PATH = os.path.join(PROJECT_ROOT, 'README.md')
BOT_STATUS_FILE = os.path.join(CONFIG_DIR, '.bot_active')
BOT_PAUSE_FILE = os.path.join(CONFIG_DIR, '.bot_paused')

def recursive_merge(default, user):
    """Recursively merge dictionary user into default."""
    if not isinstance(default, dict) or not isinstance(user, dict):
        return user if user is not None else default
    
    result = default.copy()
    for k, v in user.items():
        if k in result and isinstance(result[k], dict) and isinstance(v, dict):
            result[k] = recursive_merge(result[k], v)
        else:
            result[k] = v
    return result

@app.route('/bot_status')
def bot_status():
    if os.path.exists(BOT_STATUS_FILE):
        paused = os.path.exists(BOT_PAUSE_FILE)
        try:
            with open(BOT_STATUS_FILE, 'r') as f:
                mode = f.read().strip()
            return jsonify({'running': True, 'mode': mode, 'paused': paused})
        except:
            return jsonify({'running': True, 'mode': 'unknown', 'paused': paused})
    return jsonify({'running': False, 'mode': None, 'paused': False})

def load_persistent_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, 'r') as f:
                return json.load(f)
        except:
            pass
    return {}

def save_persistent_state(state):
    try:
        with open(STATE_FILE, 'w') as f:
            json.dump(state, f)
    except:
        pass

# Initialize locally
VERIFIED_STATUS = load_persistent_state()

def mark_verified(filename):
    VERIFIED_STATUS[filename] = True
    save_persistent_state(VERIFIED_STATUS)

def get_file_status(filename):
    filepath = os.path.join(CONFIG_DIR, filename)
    exists = os.path.exists(filepath)
    mtime = 'N/A'
    if exists:
        dt = datetime.fromtimestamp(os.path.getmtime(filepath))
        mtime = dt.strftime("%d-%b-%y %I:%M %p")
    
    is_verified = VERIFIED_STATUS.get(filename, False)
    
    return {
        'exists': exists,
        'mtime': mtime,
        'verified': is_verified
    }

import sqlite3

@app.route('/reset/configs', methods=['POST'])
def reset_configs():
    """Deletes all configuration files."""
    files_to_delete = [
        SECRETS_CONFIG,
        JOB_CONFIG,
        GEMINI_CONFIG,
        BIO_CONFIG,
        STATE_FILE
    ]
    
    deleted = []
    errors = []
    
    for fp in files_to_delete:
        if os.path.exists(fp):
            try:
                os.remove(fp)
                deleted.append(os.path.basename(fp))
            except Exception as e:
                errors.append(f"Failed to delete {os.path.basename(fp)}: {e}")
    
    global VERIFIED_STATUS
    VERIFIED_STATUS = {}
    
    if errors:
        return jsonify({'status': 'partial_error', 'message': "; ".join(errors), 'deleted': deleted}), 500
    
    return jsonify({'status': 'success', 'deleted': deleted})

@app.route('/reset/stats', methods=['POST'])
def reset_stats():
    """Deletes ALL files in work directory AND all Config files. Full Factory Reset."""
    work_dir = os.path.join(PROJECT_ROOT, "work")
    deleted = []
    errors = []

    # 1. Clean Work Directory (Logs, Resume, DBs)
    if os.path.exists(work_dir):
        for item in os.listdir(work_dir):
            # No longer skipping resume.pdf as requested
            item_path = os.path.join(work_dir, item)
            try:
                if os.path.isdir(item_path):
                    import shutil
                    shutil.rmtree(item_path)
                    deleted.append(f"{item}/")
                else:
                    os.remove(item_path)
                    deleted.append(item)
            except OSError as e:
                if os.path.isfile(item_path) and (e.winerror == 32 or getattr(e, 'errno', None) == 13):
                    try:
                        with open(item_path, 'w') as f:
                            f.truncate(0)
                        deleted.append(f"{item} (Cleared)")
                    except Exception:
                        errors.append(f"Skipped {item} (In use)")
                else:
                    errors.append(f"Failed {item}: {e}")
            except Exception as e:
                errors.append(f"Failed {item}: {e}")

    # 2. Delete Config Files
    config_files = [SECRETS_CONFIG, JOB_CONFIG, GEMINI_CONFIG, BIO_CONFIG, STATE_FILE]
    for fp in config_files:
        if os.path.exists(fp):
            try:
                os.remove(fp)
                deleted.append(os.path.basename(fp))
            except Exception as e:
                errors.append(f"Failed {os.path.basename(fp)}: {e}")
    
    global VERIFIED_STATUS
    VERIFIED_STATUS = {}
                  
    # 3. Signal Reset & Shutdown
    global DASHBOARD_PROCESS, SCOUT_DASHBOARD_PROCESS
    
    # Kill Dashboards
    if DASHBOARD_PROCESS:
        try: DASHBOARD_PROCESS.terminate()
        except: pass
    if SCOUT_DASHBOARD_PROCESS:
        try: SCOUT_DASHBOARD_PROCESS.terminate()
        except: pass
        
    with open(SIGNAL_FILE, 'w') as f:
        f.write("reset")

    # Trigger Shutdown in a separate thread so we can return response
    def trigger_shutdown():
        time.sleep(1)
        # Attempt graceful shutdown via endpoint logic re-use or direct kill
        os._exit(0) # Force kill this process so run.py sees the loop exit or we can kill from run.py
    
    threading.Thread(target=trigger_shutdown).start()

    return jsonify({
        'status': 'success', 
        'deleted': deleted, 
        'errors': errors,
        'message': "Factory Reset Initiated. Application is restarting..."
    })

@app.route('/ping')
def ping():
    return "pong"

@app.route('/')
def index():
    status = {
        'config': get_file_status('config.yaml'),
        'gemini': get_file_status('gemini_config.yaml'),
        'secrets': get_file_status('secrets.yaml'),
        'bio': get_file_status('bio_config.yaml')
    }
    return render_template('index.html', status=status, show_nag=not NAG_ACCEPTED)

@app.route('/accept_nag', methods=['POST'])
def accept_nag():
    global NAG_ACCEPTED
    NAG_ACCEPTED = True
    return jsonify({'status': 'ok'})

@app.route('/readme')
def readme():
    content = "README.md not found."
    if os.path.exists(README_PATH):
        with open(README_PATH, 'r', encoding='utf-8') as f:
            content = f.read()
    return render_template('readme.html', content=content)

@app.route('/favicon.ico')
def favicon():
    return send_from_directory(STATIC_DIR, 'favicon.ico', mimetype='image/vnd.microsoft.icon')

@app.route('/docs/<path:filename>')
def serve_docs(filename):
    docs_dir = os.path.join(PROJECT_ROOT, 'docs')
    return send_from_directory(docs_dir, filename)

DEFAULT_GEMINI_CONFIG = {
    'llm_provider': 'gemini',
    'gemini_api_key': 'YOUR_GEMINI_API_KEY_HERE',
    'model_name': DEFAULT_GEMINI_MODEL,
    'local_llm_url': 'http://127.0.0.1:8080',
    'local_model_name': 'local-model',
    'ai_settings': {
        'enable_ai_search': True,
        'let_ai_guess_answer': True,
        'application_match_threshold': 70,
        'batch_size': 5,
        'local_llm_timeout_seconds': 300,
        'local_llm_enable_thinking': False,
        'local_llm_max_tokens': 0,
        'user_prompt_timeout_seconds': 10,
        'api_retry_attempts': 3,
        'api_retry_backoff_seconds': 2,
        'max_rpd': 0,
        'max_applications': 25,
        'ban_safe': True
    }
}

@app.route('/edit/gemini', methods=['GET'])
def edit_gemini():
    if not os.path.exists(GEMINI_CONFIG):
        config = DEFAULT_GEMINI_CONFIG
    else:
        with open(GEMINI_CONFIG, 'r', encoding='utf-8') as f:
            user_config = yaml.safe_load(f) or {}
            config = recursive_merge(DEFAULT_GEMINI_CONFIG, user_config)

    if 'ai_settings' in config and 'work_dir' in config['ai_settings']:
        config['ai_settings'].pop('work_dir', None)

    return render_template(
        'gemini_config.html',
        config=config,
        settings_metadata=AI_SETTINGS_METADATA,
        default_gemini_model=DEFAULT_GEMINI_MODEL,
    )

@app.route('/save/gemini', methods=['POST'])
def save_gemini():  
    if os.path.exists(GEMINI_CONFIG):
        with open(GEMINI_CONFIG, 'r', encoding='utf-8') as f:
            user_config = yaml.safe_load(f) or {}
            config = recursive_merge(DEFAULT_GEMINI_CONFIG, user_config)
    else:
        config = recursive_merge(DEFAULT_GEMINI_CONFIG, {})

    config['llm_provider'] = request.form.get('llm_provider', 'gemini').strip()
    local_url = request.form.get('local_llm_url', 'http://127.0.0.1:8080').strip() or 'http://127.0.0.1:8080'
    is_valid_local_url, url_err = validate_local_llm_url(local_url)
    if not is_valid_local_url:
        if config['llm_provider'] == 'local':
            return jsonify({'status': 'error', 'message': f'Invalid Local LLM URL: {url_err}'}), 400
        existing_url = config.get('local_llm_url', 'http://127.0.0.1:8080')
        local_url = existing_url if validate_local_llm_url(existing_url)[0] else 'http://127.0.0.1:8080'
    config['local_llm_url'] = local_url
    config['local_model_name'] = request.form.get('local_model_name', '').strip() or 'local-model'

    api_key = request.form.get('gemini_api_key', '').strip()
    if api_key and api_key != '***Loaded***':
        config['gemini_api_key'] = api_key
    elif 'gemini_api_key' not in config:
        config['gemini_api_key'] = 'YOUR_GEMINI_API_KEY_HERE'

    config['model_name'] = request.form.get('model_name', '').strip() or config.get('model_name') or DEFAULT_GEMINI_MODEL

    if 'ai_settings' not in config:
        config['ai_settings'] = {}

    for key, val in config['ai_settings'].items():
        form_key = f"ai_setting_{key}"
        if isinstance(val, bool):
            config['ai_settings'][key] = (form_key in request.form)
        elif isinstance(val, int):
             if form_key in request.form:
                 try:
                     cleaned = request.form[form_key].replace(',', '').strip()
                     config['ai_settings'][key] = int(cleaned)
                 except:
                     pass
        elif isinstance(val, str):
            if form_key in request.form:
                config['ai_settings'][key] = request.form[form_key]

    if 'work_dir' in config['ai_settings']:
        config['ai_settings'].pop('work_dir', None)

    with open(GEMINI_CONFIG, 'w', encoding='utf-8') as f:
        yaml.dump(config, f, sort_keys=False)

    mark_verified('gemini_config.yaml')
    return redirect(url_for('index'))

@app.route('/api/test_llm_connection', methods=['POST'])
def test_llm_connection():
    data = request.get_json(silent=True) or request.form
    provider = data.get('llm_provider', 'local')
    local_url = data.get('local_llm_url', 'http://127.0.0.1:8080').strip().rstrip('/')
    
    if provider == 'local':
        is_valid_local_url, url_err = validate_local_llm_url(local_url)
        if not is_valid_local_url:
            return jsonify({
                'success': False,
                'message': f"Blocked unsafe Local LLM URL: {url_err}"
            }), 400
        if local_url.endswith('/v1'):
            test_endpoints = [
                f"{local_url}/models",
                f"{local_url[:-3]}/health",
                local_url
            ]
        else:
            test_endpoints = [
                f"{local_url}/health",
                f"{local_url}/v1/models",
                f"{local_url}/models",
                local_url
            ]
        last_error = None
        for endpoint in test_endpoints:
            try:
                req = urllib.request.Request(endpoint, headers={'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    if resp.status in (200, 204):
                        raw_body = b""
                        try:
                            read_res = resp.read()
                            if isinstance(read_res, bytes):
                                raw_body = read_res
                            elif isinstance(read_res, str):
                                raw_body = read_res.encode('utf-8', errors='ignore')
                        except Exception:
                            raw_body = b""
                        body_text = raw_body.decode('utf-8', errors='ignore').strip()
                        if body_text:
                            try:
                                parsed = json.loads(body_text)
                                if isinstance(parsed, dict):
                                    has_llm_keys = any(
                                        k in parsed
                                        for k in ("status", "data", "models", "object", "choices", "content")
                                    )
                                    is_err_payload = bool(parsed.get("error")) or (
                                        "code" in parsed
                                        and ("msg" in parsed or "message" in parsed)
                                        and not has_llm_keys
                                    )
                                    if is_err_payload:
                                        last_error = f"Server returned error payload at {endpoint}: {body_text[:150]}"
                                        continue
                            except ValueError:
                                pass
                        return jsonify({
                            'success': True,
                            'message': f"Connected successfully to local server at {local_url} (HTTP {resp.status})!"
                        })
            except urllib.error.HTTPError as he:
                last_error = str(he)
            except Exception as e:
                last_error = str(e)
                
        return jsonify({
            'success': False,
            'message': f"Could not reach server at {local_url}. Error: {last_error}"
        })
    else:
        api_key = data.get('gemini_api_key', '').strip()
        if not api_key or api_key == 'YOUR_GEMINI_API_KEY_HERE':
            return jsonify({'success': False, 'message': 'Please provide a valid Gemini API key.'})
        return jsonify({'success': True, 'message': 'Gemini API key configured.'})

AI_SETTINGS_METADATA = {
    'enable_ai_search': {
        'label': 'Enable AI Search', 
        'tooltip': 'If enabled, the bot will analyze your resume/profile to search for relevant jobs in addition to the ones manually formatted in <a href="/edit/config/job" style="color: #4CAF50; text-decoration: underline;">Job Search Parameters</a>.',
        'order': 1
    },
    'let_ai_guess_answer': {
        'label': 'Let AI Guess Answer', 
        'tooltip': 'If checked, the bot is smarter and can handle unique questions but uses Gemini API (costing tokens). Unchecking may save API calls but the bot may not be able to answer questions other than those defined.', 
        'order': 2
    },
    'application_match_threshold': {
        'label': 'Job Suitability Threshold', 
        'tooltip': 'The minimum score (0-100) a job must receive from the AI to be considered a "Match" for submitting application. Jobs below this score are skipped.',
        'order': 3
    },
    'batch_size': {
        'label': 'Batch Size', 
        'tooltip': 'Number of jobs to analyze in a single AI request. Higher values are faster but consume more context window.',
        'order': 4
    },
    'local_llm_timeout_seconds': {
        'label': 'Local LLM Timeout (Seconds)',
        'tooltip': 'Maximum seconds to wait for your local LLM server to process requests and generate responses. Recommended: 180 to 300 seconds for local inference.',
        'order': 5
    },
    'local_llm_enable_thinking': {
        'label': 'Local LLM Thinking Mode',
        'tooltip': 'Enable chain-of-thought reasoning (&lt;think&gt;) on local reasoning models (e.g. Qwen3). Leave unchecked for fast responses; enabling thinking can make profile generation and job screening much slower and cause timeouts.',
        'order': 6
    },
    'local_llm_max_tokens': {
        'label': 'Local LLM Max Output Tokens',
        'tooltip': 'Maximum output tokens per local LLM request. Leave as 0 for automatic task-based limits (2048 for profile, 1536 for batch screening, 512 for titles/QA) to prevent runaway generation.',
        'order': 7
    },
    'user_prompt_timeout_seconds': {
        'label': 'User Prompt Timeout', 
        'tooltip': 'Seconds to wait for user input (if interactive mode is on) before taking default action.',
        'order': 6
    },
    'api_retry_attempts': {
        'label': 'API Retry Attempts', 
        'tooltip': 'Number of times to retry a failed AI API call before giving up.',
        'order': 6
    },
    'api_retry_backoff_seconds': {
        'label': 'API Retry Backoff', 
        'tooltip': 'Seconds to wait between API retries.',
        'order': 7
    },
    'max_rpd': {
        'label': 'Max Daily API Requests (RPD)',
        'tooltip': 'Daily Gemini API request limit. Leave as 0 for automatic model-based defaults (500 for Flash Lite, 250 for Flash, 14400 for Gemma). Set a custom number to match your Google AI Studio tier.',
        'order': 8
    },

    'max_applications': {
        'label': 'Max Applications', 
        'tooltip': 'Maximum number of applications the bot is allowed to submit in a single session/day.',
        'order': 9
    },
    'ban_safe': {
        'label': 'Ban Safe Mode', 
        'tooltip': 'If enabled, strictly enforces the Max Applications limit and adds extra delays to prevent LinkedIn account restrictions. "Max Applications" defines the limit, "Ban Safe" enforces it rigorously.',
        'order': 10
    }
}

# Default Configuration Structures
DEFAULT_JOB_CONFIG = {
    'remote': False,
    'lessthanTenApplicants': False,
    'experienceLevel': {
        'internship': False,
        'entry': False,
        'associate': True,
        'mid-senior level': True,
        'director': True,
        'executive': True
    },
    'jobTypes': {
        'full-time': True,
        'contract': True,
        'part-time': True,
        'temporary': True,
        'internship': False,
        'other': False,
        'volunteer': False
    },
    'date': {
        'all time': False,
        'month': False,
        'week': True,
        '24 hours': False
    },
    'positions': [],
    'locations': [],
    'residentStatus': False,
    'distance': 100,
    'outputFileDirectory': './work/',
    'companyBlacklist': [],
    'titleBlacklist': [],
    'posterBlacklist': [],
    'uploads': {'resume': ''},
    'checkboxes': {
        'driversLicence': True,
        'requireVisa': True,
        'legallyAuthorized': False,
        'certifiedProfessional': True,
        'urgentFill': False,
        'commute': True,
        'remote': True,
        'drugTest': True,
        'assessment': True,
        'backgroundCheck': True,
        'hybrid': True,
        'Australian citizen': False,
        'Canadian citizen': False,
        'Chinese citizen': False,
        'EU citizen': False,
        'GCC citizen': False,
        'Russian citizen': False,
        'UK citizen': False,
        'US citizen': False
    },
    'universityGpa': "",
    'degreeCompleted': [],
    'salaryMinimum': "",
    'languages': {'english': 'Native or bilingual'},
    'noticePeriod': "",
    'experience': {'default': ""},
    'eeo': {}
}

@app.route('/edit/config/job', methods=['GET'])
def edit_job_config():
    if not os.path.exists(JOB_CONFIG):
        config = DEFAULT_JOB_CONFIG.copy()
    else:
        with open(JOB_CONFIG, 'r', encoding='utf-8') as f:
            user_config = yaml.safe_load(f) or {}
            config = recursive_merge(DEFAULT_JOB_CONFIG, user_config)

    # Verify resume existence logic
    uploads = config.get('uploads') or {}
    resume_path = uploads.get('resume', '')
    status = {'valid_resume': os.path.exists(resume_path) if resume_path else False}

    return render_template('job_config.html', config=config, status=status)

def _validate_pdf_upload(file_storage, max_bytes=15 * 1024 * 1024):
    """Ensure uploaded resume is a real, size-bounded PDF file."""
    filename = (getattr(file_storage, 'filename', '') or '').strip()
    if not filename.lower().endswith('.pdf'):
        return False, "Only .pdf files are allowed."
    stream = file_storage.stream
    try:
        pos = stream.tell()
    except Exception:
        pos = 0
    try:
        stream.seek(0)
        header = stream.read(5)
        if header != b'%PDF-':
            return False, "Invalid PDF file (missing %PDF- signature)."
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        if size <= 0 or size > max_bytes:
            return False, f"PDF size must be between 1 byte and {max_bytes // (1024 * 1024)} MB."
    finally:
        try:
            stream.seek(pos)
        except Exception:
            try:
                stream.seek(0)
            except Exception:
                pass
    return True, None


@app.route('/upload/resume', methods=['POST'])
def upload_resume_ajax():
    if os.path.exists(JOB_CONFIG):
        with open(JOB_CONFIG, 'r', encoding='utf-8') as f:
            config = yaml.safe_load(f) or {}
    else:
        config = DEFAULT_JOB_CONFIG.copy()

    if 'resume_file' not in request.files:
        return jsonify({'status': 'error', 'message': 'No file part'}), 400
        
    file = request.files['resume_file']
    if file.filename == '':
        return jsonify({'status': 'error', 'message': 'No selected file'}), 400
        
    if file:
        is_valid_pdf, pdf_err = _validate_pdf_upload(file)
        if not is_valid_pdf:
            return jsonify({'status': 'error', 'message': pdf_err}), 400

        # Create work dir
        data_dir = os.path.join(PROJECT_ROOT, 'work')
        if not os.path.exists(data_dir): os.makedirs(data_dir)
        
        # Save file
        filename = 'resume.pdf' 
        save_path = os.path.join(data_dir, filename)
        file.save(save_path)
        
        # Update config path
        if 'uploads' not in config: config['uploads'] = {}
        config['uploads']['resume'] = save_path
        
        # Save config
        with open(JOB_CONFIG, 'w', encoding='utf-8') as f:
            yaml.dump(config, f, sort_keys=False)
            
        mark_verified('config.yaml')
        
        return jsonify({'status': 'success', 'path': save_path})
    
    return jsonify({'status': 'error', 'message': 'Unknown error'}), 500

@app.route('/save/config/job', methods=['POST'])
def save_job_config():
    if os.path.exists(JOB_CONFIG):
        with open(JOB_CONFIG, 'r', encoding='utf-8') as f:
            config = yaml.safe_load(f) or {}
    else:
        config = DEFAULT_JOB_CONFIG.copy()

    form = request.form

    # 1. Booleans
    bool_keys = ['remote', 'lessthanTenApplicants', 'residentStatus']
    for k in bool_keys:
        config[k] = (k in form)
    
    config['distance'] = int(form.get('distance', 100))

    # 2. Date Filter (Radio)
    target_date = form.get('date_filter', 'week')
    for k in config['date']:
        config['date'][k] = (k == target_date)

    # 3. Deep Dicts - Experience & JobType
    if 'experienceLevel' in config:
        for level in config['experienceLevel']:
            form_key = f"exp_level_{level}"
            config['experienceLevel'][level] = (form_key in form)

    if 'jobTypes' in config:
        for jtype in config['jobTypes']:
            form_key = f"job_type_{jtype}"
            config['jobTypes'][jtype] = (form_key in form)

    # 4. Text Areas (Lists)
    def parse_list(text):
        return [line.strip() for line in text.split('\n') if line.strip()]

    config['positions'] = parse_list(form.get('positions', ''))
    config['locations'] = parse_list(form.get('locations', ''))
    config['companyBlacklist'] = parse_list(form.get('companyBlacklist', ''))
    config['titleBlacklist'] = parse_list(form.get('titleBlacklist', ''))
    config['posterBlacklist'] = parse_list(form.get('posterBlacklist', ''))

    # 5. Simple Values
    config['salaryMinimum'] = form.get('salaryMinimum', '').strip()
    config['noticePeriod'] = form.get('noticePeriod', '').strip()
    config['universityGpa'] = form.get('universityGpa', '').strip()
    config['degreeCompleted'] = request.form.getlist('degreeCompleted')

    # 6. Checkboxes (Massive list)
    if 'checkboxes' in config:
        for k, v in config['checkboxes'].items():
            if isinstance(v, bool):
                config['checkboxes'][k] = (f"chk_{k}" in form)

    # 7. File Upload (Resume)
    if 'resume_file' in request.files:
        file = request.files['resume_file']
        if file and file.filename:
            is_valid_pdf, pdf_err = _validate_pdf_upload(file)
            if not is_valid_pdf:
                return pdf_err, 400
            # Create work dir
            data_dir = os.path.join(PROJECT_ROOT, 'work')
            if not os.path.exists(data_dir): os.makedirs(data_dir)
            
            # Save file
            filename = 'resume.pdf' # Force name for simplicity or use file.filename
            save_path = os.path.join(data_dir, filename)
            file.save(save_path)
            
            config['uploads']['resume'] = save_path

    # 8. Languages
    target_langs = ['english', 'arabic', 'french', 'german', 'chinese', 'korean', 'japanese']
    if 'languages' not in config: config['languages'] = {}
    
    for lang in target_langs:
        val = form.get(f'lang_{lang}')
        if val:
            config['languages'][lang] = val

    # Save
    with open(JOB_CONFIG, 'w', encoding='utf-8') as f:
        yaml.dump(config, f, sort_keys=False)

    mark_verified('config.yaml')
    return redirect(url_for('index'))

# Default Secrets Structure
DEFAULT_SECRETS = {
    'email': "",
    'personalInfo': {
        'Pronouns': "",
        'First Name': "",
        'Last Name': "",
        'Phone Country Code': "",
        'Mobile Phone Number': "",
        'Street address': "",
        'City': "",
        'State': "",
        'Zip': "",
        'Country': "",
        'Linkedin': "",
        'Website': ""
    }
}

@app.route('/edit/config/secrets', methods=['GET'])
def edit_secrets_config():
    if not os.path.exists(SECRETS_CONFIG):
        config = DEFAULT_SECRETS.copy()
    else:
        with open(SECRETS_CONFIG, 'r', encoding='utf-8') as f:
            user_config = yaml.safe_load(f) or {}
            config = recursive_merge(DEFAULT_SECRETS, user_config)

    config.pop('password', None)
    return render_template('secrets_config.html', config=config)

@app.route('/save/config/secrets', methods=['POST'])
def save_secrets_config():
    if os.path.exists(SECRETS_CONFIG):
         with open(SECRETS_CONFIG, 'r', encoding='utf-8') as f:
            config = yaml.safe_load(f) or {}
    else:
        config = DEFAULT_SECRETS.copy()
    
    # 1. Login (manual browser login is used; never store LinkedIn password)
    config['email'] = request.form.get('email', '').strip()
    config.pop('password', None)
    
    # 2. Personal Info
    if 'personalInfo' not in config:
        config['personalInfo'] = {}
        
    info_keys = ['Pronouns', 'First Name', 'Last Name', 'Phone Country Code', 
                 'Mobile Phone Number', 'Street address', 'City', 
                 'State', 'Zip', 'Country', 'Linkedin', 'Website']
                 
    for key in info_keys:
        val = request.form.get(f'info_{key}', '').strip()
        config['personalInfo'][key] = val

    with open(SECRETS_CONFIG, 'w', encoding='utf-8') as f:
        yaml.dump(config, f, sort_keys=False)

    mark_verified('secrets.yaml')
    return redirect(url_for('index'))

@app.route('/edit/config/bio', methods=['GET'])
def edit_bio_config():
    DEFAULT_BIO = {'bio_text': ""}
    
    if not os.path.exists(BIO_CONFIG):
        config = DEFAULT_BIO.copy()
    else:
        with open(BIO_CONFIG, 'r', encoding='utf-8') as f:
            user_config = yaml.safe_load(f) or {}
            config = recursive_merge(DEFAULT_BIO, user_config)

    return render_template('bio_config.html', config=config)

@app.route('/save/config/bio', methods=['POST'])
def save_bio_config():
    DEFAULT_BIO = {'bio_text': ""}
    
    if os.path.exists(BIO_CONFIG):
         with open(BIO_CONFIG, 'r', encoding='utf-8') as f:
            config = yaml.safe_load(f) or {}
    else:
        config = DEFAULT_BIO.copy()
    
    config['bio_text'] = request.form.get('bio_text', '').strip()

    with open(BIO_CONFIG, 'w', encoding='utf-8') as f:
        yaml.dump(config, f, sort_keys=False)

    mark_verified('bio_config.yaml')
    return redirect(url_for('index'))

@app.route('/edit/config/<filename>', methods=['GET'])
def edit_config(filename):
    # Route config.yaml to new editor
    if filename == 'config.yaml':
        return redirect(url_for('edit_job_config'))
    
    # Route secrets.yaml to new editor
    if filename == 'secrets.yaml':
        return redirect(url_for('edit_secrets_config'))

    # Route bio_config.yaml to new editor
    if filename == 'bio.yaml':
        return redirect(url_for('edit_bio_config'))

    return "Invalid file", 400

@app.route('/save/generic/<filename>', methods=['POST'])
def save_generic(filename):
    if filename not in ['config.yaml', 'secrets.yaml', 'bio_config.yaml']:
        return "Invalid file", 400
    
    content = request.form.get('file_content')
    # Validate YAML
    try:
        yaml.safe_load(content)
    except yaml.YAMLError as e:
        return f"Invalid YAML: {e}", 400

    target = os.path.join(CONFIG_DIR, filename)
    with open(target, 'w', encoding='utf-8') as f:
        f.write(content)
        
    mark_verified(filename)
    return redirect(url_for('index'))

@app.route('/intelligence')
def intelligence_dashboard():
    return render_template('intelligence.html')

@app.route('/api/intelligence/seeds', methods=['GET'])
def get_seeds():
    work_dir = os.path.join(PROJECT_ROOT, 'work')
    seeds_path = os.path.join(work_dir, "ml_seeds.json")
    qa_cache_path = os.path.join(work_dir, "qa_cache.json")
    
    seeds = []

    # 1. Load Seeds
    if os.path.exists(seeds_path):
        try:
           with open(seeds_path, 'r', encoding='utf-8') as f:
               seeds = json.load(f)
        except:
           pass
    
    if not seeds:
        seeds = DEFAULT_SEEDS
        if not os.path.exists(work_dir): os.makedirs(work_dir)
        try:
            with open(seeds_path, 'w', encoding='utf-8') as f:
                json.dump(DEFAULT_SEEDS, f, indent=2)
        except:
            pass

    # 2. Filter (Show only Learned + Custom Rules)
    default_questions = set(s[0] for s in DEFAULT_SEEDS)
    
    display_seeds = [s for s in seeds if s[0] not in default_questions]

    # 3. Merge Learned Answers (QA Cache)
    if os.path.exists(qa_cache_path):
        try:
            with open(qa_cache_path, 'r', encoding='utf-8') as f:
                cache = json.load(f)
                
          
            existing_questions = set(s[0] for s in seeds) # Check against ALL saved seeds to avoid duplicates
            
            for q, a in cache.items():
                if q not in existing_questions:
                    # Add learned answer
                    display_seeds.append([q, f"raw:{a}"])
        except Exception as e:
            print(f"Error loading qa_cache: {e}")
        
    return jsonify(display_seeds)

@app.route('/api/intelligence/seeds', methods=['POST'])
def save_seeds():
    try:
        new_seeds = request.json
        if not isinstance(new_seeds, list):
            return jsonify({'error': 'Invalid format'}), 400
            
        work_dir = os.path.join(PROJECT_ROOT, 'work')
        if not os.path.exists(work_dir): os.makedirs(work_dir)
        seeds_path = os.path.join(work_dir, "ml_seeds.json")
        
        with open(seeds_path, 'w', encoding='utf-8') as f:
            json.dump(new_seeds, f, indent=2)
            
        return jsonify({'status': 'success'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/intelligence/instruction', methods=['GET', 'POST'])
def handle_instruction():
    if not os.path.exists(GEMINI_CONFIG):
         return jsonify({'instruction': ''})

    if request.method == 'GET':
        try:
            with open(GEMINI_CONFIG, 'r', encoding='utf-8') as f:
                config = yaml.safe_load(f) or {}
            
            settings = config.get('ai_settings', {})
            return jsonify({'instruction': settings.get('custom_instruction_prompt', '')})
        except:
             return jsonify({'instruction': ''})

    if request.method == 'POST':
        try:
            data = request.json
            new_instruction = data.get('instruction', '').strip()
            
            with open(GEMINI_CONFIG, 'r', encoding='utf-8') as f:
                config = yaml.safe_load(f) or {}
                
            if 'ai_settings' not in config: config['ai_settings'] = {}
            config['ai_settings']['custom_instruction_prompt'] = new_instruction
            
            with open(GEMINI_CONFIG, 'w', encoding='utf-8') as f:
                yaml.dump(config, f, sort_keys=False)
                
            return jsonify({'status': 'success'})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

@app.route('/validate', methods=['GET'])
def validate_configs():
    missing = []
    if not os.path.exists(JOB_CONFIG):
        missing.append('Job Search Parameters (config.yaml)')
    if not os.path.exists(GEMINI_CONFIG):
        missing.append('AI Model Settings (gemini_config.yaml)')
    if not os.path.exists(SECRETS_CONFIG):
        missing.append('Secret Credentials (secrets.yaml)')
    
    return jsonify({'valid': len(missing) == 0, 'missing': missing})

def _launch_streamlit_dashboard(process, script_name, port, label, timeout=15.0):
    """Start a Streamlit dashboard process if needed and wait until its port accepts connections."""
    if process is None or process.poll() is not None:
        dashboard_path = os.path.join(BASE_DIR, script_name)
        print(f"Launching {label} from: {dashboard_path}")

        process = subprocess.Popen(
            [
                sys.executable, "-m", "streamlit", "run", script_name,
                f"--server.port={port}",
                "--server.address=127.0.0.1",
                "--server.headless=true",
                "--browser.gatherUsageStats=false",
            ],
            cwd=BASE_DIR,
            shell=False,
        )

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    time.sleep(0.3)
                    break
            except OSError:
                time.sleep(0.25)

    return process

@app.route('/dashboard')
def open_dashboard():
    global DASHBOARD_PROCESS
    DASHBOARD_PROCESS = _launch_streamlit_dashboard(
        DASHBOARD_PROCESS, 'dashboard.py', 8501, 'dashboard'
    )
    return redirect("http://localhost:8501")

SCOUT_DASHBOARD_PROCESS = None

@app.route('/scout_dashboard')
def open_scout_dashboard():
    global SCOUT_DASHBOARD_PROCESS
    SCOUT_DASHBOARD_PROCESS = _launch_streamlit_dashboard(
        SCOUT_DASHBOARD_PROCESS, 'scout_dashboard.py', 8511, 'Scout Dashboard'
    )
    return redirect("http://localhost:8511")

@app.route('/run', methods=['POST'])
def run_bot():

    if os.path.exists(BOT_PAUSE_FILE):
        try:
            os.remove(BOT_PAUSE_FILE)
        except Exception:
            pass

    with open(SIGNAL_FILE, 'w') as f:
        f.write("done")
    return jsonify({'status': 'success', 'message': 'Bot starting in background'})

SCOUT_PROCESS = None

@app.route('/run_scout', methods=['POST'])
def run_scout():
    # Signal main process to run ScoutBot
    if os.path.exists(BOT_PAUSE_FILE):
        try:
            os.remove(BOT_PAUSE_FILE)
        except Exception:
            pass

    with open(SIGNAL_FILE, 'w') as f:
        f.write("scout")
    return jsonify({'status': 'success', 'message': 'Scout Mode starting...'})

@app.route('/pause_bot', methods=['POST'])
def pause_bot():
    if not os.path.exists(BOT_STATUS_FILE):
        return jsonify({'status': 'ignored', 'paused': False, 'message': 'Bot not running.'})
    try:
        with open(BOT_PAUSE_FILE, 'w') as f:
            f.write('paused')
        return jsonify({'status': 'success', 'paused': True, 'message': 'Pause signal sent.'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@app.route('/resume_bot', methods=['POST'])
def resume_bot():
    if os.path.exists(BOT_PAUSE_FILE):
        try:
            os.remove(BOT_PAUSE_FILE)
            return jsonify({'status': 'success', 'paused': False, 'message': 'Resume signal sent.'})
        except Exception as e:
            return jsonify({'status': 'error', 'message': str(e)}), 500
    return jsonify({'status': 'ignored', 'paused': False, 'message': 'Bot is not paused.'})

@app.route('/stop_bot', methods=['POST'])
def stop_bot():
    if os.path.exists(BOT_PAUSE_FILE):
        try:
            os.remove(BOT_PAUSE_FILE)
        except Exception:
            pass
    if os.path.exists(BOT_STATUS_FILE):
        try:
            os.remove(BOT_STATUS_FILE)
            return jsonify({'status': 'success', 'message': 'Stop signal sent.'})
        except Exception as e:
            return jsonify({'status': 'error', 'message': str(e)}), 500
    return jsonify({'status': 'ignored', 'message': 'Bot not running.'})

@app.route('/reset/scout', methods=['POST'])
def reset_scout_data():
    try:
        try:
            from app.bot.database import JobDatabase
        except ImportError:
            from bot.database import JobDatabase
        work_dir = os.path.join(PROJECT_ROOT, "work")
        db = JobDatabase(work_dir)
        if db.clear_scout_table():
            return jsonify({'status': 'success', 'message': 'Scout data cleared.'})
        else:
            return jsonify({'status': 'error', 'message': 'Failed to clear data.'}), 500
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@app.route('/backup', methods=['POST'])
def backup_data():
    try:
        payload = request.get_json(silent=True) or {}
        categories = payload.get('categories', [])
        zip_buf, included_files = create_backup_zip(PROJECT_ROOT, categories)
        if not included_files:
            return jsonify({'status': 'error', 'message': 'No matching files found for selected backup options.'}), 400
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        return send_file(
            zip_buf,
            mimetype='application/zip',
            as_attachment=True,
            download_name=f'linkedin_easyapply_backup_{timestamp}.zip',
        )
    except ValueError as e:
        return jsonify({'status': 'error', 'message': str(e)}), 400
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Backup failed: {e}'}), 500


@app.route('/restore', methods=['POST'])
def restore_data():
    if os.path.exists(BOT_STATUS_FILE):
        return jsonify({'status': 'error', 'message': 'Please stop the bot before restoring a backup.'}), 409

    uploaded = request.files.get('file')
    if not uploaded or not uploaded.filename:
        return jsonify({'status': 'error', 'message': 'No backup file uploaded.'}), 400
    if not uploaded.filename.lower().endswith('.zip'):
        return jsonify({'status': 'error', 'message': 'Backup file must be a .zip archive.'}), 400

    raw_categories = request.form.get('categories', '[]')
    try:
        categories = json.loads(raw_categories) if isinstance(raw_categories, str) else raw_categories
    except json.JSONDecodeError:
        return jsonify({'status': 'error', 'message': 'Invalid categories format.'}), 400

    try:
        zip_bytes = uploaded.read()
        result = restore_backup_zip(PROJECT_ROOT, zip_bytes, categories)
        restored = result.get('restored', [])
        if 'config/config.yaml' in restored:
            VERIFIED_STATUS['job'] = True
        if 'config/gemini_config.yaml' in restored:
            VERIFIED_STATUS['gemini'] = True
        if 'config/bio_config.yaml' in restored:
            VERIFIED_STATUS['bio'] = True
        save_persistent_state({'verified': VERIFIED_STATUS})
        return jsonify({'status': 'success', 'restored': restored, 'skipped': result.get('skipped', [])})
    except ValueError as e:
        return jsonify({'status': 'error', 'message': str(e)}), 400
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Restore failed: {e}'}), 500

@app.route('/get_logs')
def get_logs():
    log_path = os.path.join(PROJECT_ROOT, "work", "bot.log")
    if os.path.exists(log_path):
        try:
            with open(log_path, 'r', encoding='utf-8') as f:
                lines = f.readlines()
                return jsonify({'logs': lines[-500:]}) # Return last 500 lines
        except Exception as e:
            return jsonify({'logs': [f"Error reading logs: {str(e)}"]})
    return jsonify({'logs': []})

@app.route('/shutdown', methods=['POST'])
def shutdown():
    print("Shutting down server...")
    
    # Clean up child processes with standard terminate
    global DASHBOARD_PROCESS, SCOUT_DASHBOARD_PROCESS
    if DASHBOARD_PROCESS:
        try: DASHBOARD_PROCESS.terminate()
        except: pass
        
    if SCOUT_DASHBOARD_PROCESS:
        try: SCOUT_DASHBOARD_PROCESS.terminate()
        except: pass

    with open(SIGNAL_FILE, 'w') as f:
        f.write("abort")
        
    func = request.environ.get('werkzeug.server.shutdown')
    if func:
        func()
    
    def force_exit():
        time.sleep(1)
        os._exit(0)
    
    threading.Thread(target=force_exit).start()
    return "Server shutting down..."

def run_server():
    print("DEBUG: Executing app.run()")
    app.run(host='127.0.0.1', port=5001, debug=False, use_reloader=False, threaded=True)

def wait_for_server_ready(url="http://127.0.0.1:5001/ping", timeout=15.0, process=None):
    """Poll the Flask /ping endpoint until ready, or fail early if the child exited."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if process is not None and process.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.2)
    return False


def run_configuration_wizard():
    print("Starting Configuration UI on http://localhost:5001")
    if os.path.exists(SIGNAL_FILE):
        try:
            os.remove(SIGNAL_FILE)
        except:
            pass

    proc = subprocess.Popen(
        [sys.executable, os.path.abspath(__file__)],
        cwd=os.path.dirname(os.path.abspath(__file__)),
    )
    if not wait_for_server_ready(process=proc):
        print("Warning: Configuration UI did not respond to /ping within timeout.")
    return proc
    
def wait_for_user():
    print("Waiting for user to complete configuration...")
    while not os.path.exists(SIGNAL_FILE):
        time.sleep(1)
    
    status = "done"
    try:
        with open(SIGNAL_FILE, 'r') as f:
            status = f.read().strip()
        
        if status == 'abort':
            print("\nUser aborted via Nag Screen. Exiting...")
            sys.exit(0)
        
        if status == 'reset':
             return 'reset'
    except Exception as e:
        pass
    
    # Returning status so run.py knows what to do (done vs scout)
    time.sleep(2) 
    return status

if __name__ == '__main__':
    run_server() 
