import json
import os
import re
import io
import time
import socket
import random
import threading
from PIL import Image
import base64
import requests
from datetime import datetime
from functools import wraps

from flask import (Flask, render_template, request, redirect, url_for,
                   session, jsonify, flash, send_file, send_from_directory)
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__, template_folder='templates', static_folder='static')
app.secret_key = 'super_secret_key_10_class'
app.config['MAX_CONTENT_LENGTH'] = 5 * 1024 * 1024

USERS_FILE = 'users.json'
POOL_FILE = 'pool.json'
DB_FILE = 'quizzes.json'
UPLOAD_FOLDER = os.path.join('static', 'uploads')

if not os.path.exists(UPLOAD_FOLDER):
    os.makedirs(UPLOAD_FOLDER)

ALLOWED_THEMES = ('modern', 'dark-modern', 'circus', 'retro', 'neon', 'industrial')
ALLOWED_MODES = ('classic', 'educational', 'speed', 'timed')
LOGIN_RE = re.compile(r'^[A-Za-zА-Яа-яЁё0-9_.-]{3,20}$')
NEON_RE = re.compile(r'^#[0-9a-fA-F]{6}$')

WAIT_DEFAULT_TITLE = "Ожидание"
WAIT_DEFAULT_SUBTITLE = "Ожидайте начала викторины."
WAIT_ANSWER_TITLE = "Ответ принят"
WAIT_ANSWER_SUBTITLE = "Ожидание остальных участников."
WAIT_TIMEOUT_TITLE = "Время вышло"
WAIT_TIMEOUT_NEXT_SUBTITLE = "Ответ не засчитан. Ожидайте следующий вопрос."
WAIT_TIMEOUT_FINAL_SUBTITLE = "Ответ не засчитан. Ожидайте подведения итогов."

file_lock = threading.Lock()
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GITHUB_REPO = "14nadctak/quiz-project"
_cache = {}
_sha_map = {}

def load_json(path, default):
    with file_lock:
        if not GITHUB_TOKEN:
            tmp_path = os.path.join('/tmp', path)
            real_path = tmp_path if os.path.exists(tmp_path) else path
            if not os.path.exists(real_path):
                return default
            with open(real_path, 'r', encoding='utf-8') as f:
                try:
                    return json.load(f)
                except json.JSONDecodeError:
                    return default

        now = time.time()
        if path in _cache and now - _cache[path][0] < 2.0:
            return json.loads(_cache[path][1])

        url = "https://" + "api." + "github.com" + f"/repos/{GITHUB_REPO}/contents/{path}"
        headers = {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github.v3+json"}
        r = requests.get(url, headers=headers, timeout=10)
        if r.status_code == 200:
            info = r.json()
            _sha_map[path] = info["sha"]
            raw = base64.b64decode(info.get("content", "")).decode("utf-8").strip()
            if not raw and info.get("download_url"):
                raw_resp = requests.get(info["download_url"], headers={"Authorization": f"token {GITHUB_TOKEN}"}, timeout=10)
                if raw_resp.status_code == 200:
                    raw = raw_resp.text.strip()
            if raw:
                _cache[path] = (now, raw)
                return json.loads(raw)
        return default

def save_json(path, data):
    with file_lock:
        raw = json.dumps(data, ensure_ascii=False, indent=4)
        if not GITHUB_TOKEN:
            with open(os.path.join('/tmp', path), 'w', encoding='utf-8') as f:
                f.write(raw)
            return

        url = "https://" + "api." + "github.com" + f"/repos/{GITHUB_REPO}/contents/{path}"
        headers = {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github.v3+json"}
        encoded = base64.b64encode(raw.encode("utf-8")).decode("utf-8")

        if path not in _sha_map:
            info = requests.get(url, headers=headers, timeout=10).json()
            if "sha" in info:
                _sha_map[path] = info["sha"]

        for _ in range(3):
            payload = {"message": f"update {path}", "content": encoded}
            if path in _sha_map:
                payload["sha"] = _sha_map[path]
            r = requests.put(url, headers=headers, json=payload, timeout=10)
            if r.status_code in (200, 201):
                _sha_map[path] = r.json()["content"]["sha"]
                _cache[path] = (time.time(), raw)
                return
            info = requests.get(url, headers=headers, timeout=10).json()
            if "sha" in info:
                _sha_map[path] = info["sha"]

def compress_image_to_base64(file_storage):
    try:
        img = Image.open(file_storage.stream)
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        img.thumbnail((800, 800))
        buf = io.BytesIO()
        img.save(buf, format="WEBP", quality=75)
        b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
        return f"data:image/webp;base64,{b64}"
    except Exception:
        file_storage.stream.seek(0)
        mime = file_storage.mimetype or 'image/png'
        b64 = base64.b64encode(file_storage.read()).decode('utf-8')
        return f"data:{mime};base64,{b64}"


def load_data():
    return load_json(DB_FILE, {})


def save_data(data):
    save_json(DB_FILE, data)


def session_or_none(db, quiz_id):
    quiz = db.get(quiz_id)
    if quiz is None or 'questions' not in quiz:
        return None
    return quiz


def set_wait_message(title, subtitle):
    session['wait_title'] = title
    session['wait_subtitle'] = subtitle


def clear_wait_message():
    session.pop('wait_title', None)
    session.pop('wait_subtitle', None)


def is_last_question(quiz, q_idx):
    questions = quiz.get('questions') or []
    return q_idx >= len(questions) - 1


def set_timeout_wait_message(quiz, q_idx):
    set_wait_message(
        WAIT_TIMEOUT_TITLE,
        WAIT_TIMEOUT_FINAL_SUBTITLE if is_last_question(quiz, q_idx) else WAIT_TIMEOUT_NEXT_SUBTITLE
    )


# ======================================================================
#  АВТОРИЗАЦИЯ
# ======================================================================
def load_users():
    users = load_json(USERS_FILE, {})
    if 'admin' not in users:
        users['admin'] = {
            "password": generate_password_hash('admin'),
            "role": "admin",
            "created": datetime.now().strftime('%d.%m.%Y %H:%M'),
            "created_ts": time.time()
        }
        save_json(USERS_FILE, users)
    return users


def get_user_record():
    login = session.get('user')
    if not login:
        return None
    rec = load_users().get(login)
    if rec is None:
        session.clear()
        return None
    return login, rec


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if get_user_record() is None:
            flash('Сначала войдите в аккаунт.', 'error')
            return redirect(url_for('index'))
        return view(*args, **kwargs)
    return wrapper


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        rec = get_user_record()
        if rec is None:
            flash('Сначала войдите в аккаунт.', 'error')
            return redirect(url_for('index'))
        if rec[1]['role'] != 'admin':
            flash('Этот раздел доступен только администраторам.', 'error')
            return redirect(url_for('pool_page'))
        return view(*args, **kwargs)
    return wrapper


@app.context_processor
def inject_user():
    rec = get_user_record()
    if rec:
        return {'user_login': rec[0], 'user_role': rec[1]['role']}
    return {'user_login': None, 'user_role': None}


@app.route("/login", methods=["POST"])
def login():
    login_name = request.form.get('login', '').strip()
    password = request.form.get('password', '')
    rec = load_users().get(login_name)
    if rec is None or not check_password_hash(rec['password'], password):
        flash('Неверный логин или пароль.', 'error')
        return redirect(url_for('index'))
    session.clear()
    session['user'] = login_name
    flash(f'Вы вошли как {login_name}.', 'ok')
    return redirect(url_for('pool_page'))


@app.route("/register", methods=["POST"])
def register():
    login_name = request.form.get('login', '').strip()
    password = request.form.get('password', '')
    password2 = request.form.get('password2', '')

    if not LOGIN_RE.match(login_name):
        flash('Логин: 3–20 символов, только буквы, цифры и _ . -', 'error')
        return redirect(url_for('index'))
    if len(password) < 4:
        flash('Пароль должен быть не короче 4 символов.', 'error')
        return redirect(url_for('index'))
    if password != password2:
        flash('Пароли не совпадают.', 'error')
        return redirect(url_for('index'))

    users = load_users()
    if login_name in users:
        flash('Такой логин уже занят.', 'error')
        return redirect(url_for('index'))

    users[login_name] = {
        "password": generate_password_hash(password),
        "role": "host",
        "created": datetime.now().strftime('%d.%m.%Y %H:%M'),
        "created_ts": time.time()
    }
    save_json(USERS_FILE, users)
    session.clear()
    session['user'] = login_name
    flash(f'Аккаунт {login_name} создан! Вы ведущий.', 'ok')
    return redirect(url_for('pool_page'))


@app.route('/<path:filename>')
def serve_root_assets(filename):
    if filename.endswith(('.webp', '.png', '.jpg', '.jpeg', '.gif', '.svg')):
        return send_from_directory('.', filename)
    return "Not Found", 404


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for('index'))


@app.route("/admin")
@admin_required
def admin_page():
    users = load_users()
    users_list = sorted(users.items(), key=lambda kv: kv[1].get('created_ts', 0))
    return render_template("admin.html", users_list=users_list)


@app.route("/admin/<username>/grant", methods=["POST"])
@admin_required
def admin_grant(username):
    users = load_users()
    if username in users:
        users[username]['role'] = 'admin'
        save_json(USERS_FILE, users)
        flash(f'Аккаунту {username} выданы права администратора.', 'ok')
    return redirect(url_for('admin_page'))


@app.route("/admin/<username>/revoke", methods=["POST"])
@admin_required
def admin_revoke(username):
    if username == session.get('user'):
        flash('Нельзя забрать админку у самого себя.', 'error')
        return redirect(url_for('admin_page'))
    users = load_users()
    if username in users:
        users[username]['role'] = 'host'
        save_json(USERS_FILE, users)
        flash(f'У аккаунта {username} отозваны права администратора.', 'ok')
    return redirect(url_for('admin_page'))


# ======================================================================
#  ГЛАВНАЯ И ПУЛ
# ======================================================================
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/join", methods=["POST"])
def join_by_code():
    code = request.form.get('code', '').strip()
    db = load_data()
    quiz = session_or_none(db, code)
    if quiz is None:
        flash('Игра с таким кодом не найдена.', 'error')
        return redirect(url_for('index'))
    return redirect(url_for('student_join', quiz_id=code))


def load_pool():
    return load_json(POOL_FILE, {})


def save_pool(pool):
    save_json(POOL_FILE, pool)


def normalize_quiz(data):
    if not isinstance(data, dict):
        return None, 'Структура файла не распознана.'
    title = str(data.get('title') or '').strip()
    if not title:
        return None, 'Нет названия (title).'
    raw_questions = data.get('questions')
    if raw_questions is None and data.get('question') is not None:
        raw_questions = [data]
    if not isinstance(raw_questions, list) or not raw_questions:
        return None, 'Нет вопросов (questions).'

    questions = []
    for i, q in enumerate(raw_questions, 1):
        if not isinstance(q, dict):
            return None, f'Вопрос №{i} неверный.'
        text = str(q.get('text') or q.get('question') or '').strip()
        options = q.get('options')
        if not text or not isinstance(options, list) or len(options) < 2:
            return None, f'Вопрос №{i}: нужен текст и >=2 варианта.'
        try:
            correct = int(q.get('correct', 0))
        except (TypeError, ValueError):
            correct = 0
        if not (0 <= correct < len(options)):
            return None, f'Вопрос №{i}: неверный номер ответа.'
        image = q.get('image')
        if not isinstance(image, str) or not image:
            image = None
        elif not image.startswith('data:') and not os.path.exists(os.path.join(UPLOAD_FOLDER, image)):
            image = None
        expl_img = q.get('explanation_image')
        if not isinstance(expl_img, str) or not expl_img:
            expl_img = None
        elif not expl_img.startswith('data:') and not os.path.exists(os.path.join(UPLOAD_FOLDER, expl_img)):
            expl_img = None
        questions.append({

            "text": text, "image": image,
            "options": [str(o) for o in options],
            "correct": correct, "explanation": str(q.get('explanation') or ''),
            "explanation_image": expl_img
        })

    theme = data.get('theme') if data.get('theme') in ALLOWED_THEMES else 'modern'
    neon = str(data.get('neon_color') or '') if NEON_RE.match(str(data.get('neon_color') or '')) else '#00ffff'
    mode = data.get('mode') if data.get('mode') in ALLOWED_MODES else 'classic'
    try:
        time_limit_seconds = int(data.get('time_limit_seconds', 30))
    except (TypeError, ValueError):
        time_limit_seconds = 30
    time_limit_seconds = max(5, min(time_limit_seconds, 300))

    return {"title": title, "theme": theme, "neon_color": neon, "mode": mode,
            "time_limit_seconds": time_limit_seconds, "questions": questions}, None


@app.route("/pool")
@login_required
def pool_page():
    pool = load_pool()
    # Скрываем черновики из общего списка
    quizzes = sorted(
        [(pid, q) for pid, q in pool.items() if not pid.startswith('draft_')],
        key=lambda kv: kv[1].get('added_ts', 0), reverse=True
    )
    return render_template("pool.html", quizzes=quizzes)


@app.route("/pool/upload", methods=["POST"])
@admin_required
def pool_upload():
    file = request.files.get('quiz_file')
    if file is None or file.filename == '':
        flash('Выберите файл (.json).', 'error')
        return redirect(url_for('pool_page'))
    try:
        data = json.load(file.stream)
    except Exception:
        flash('Не удалось прочитать JSON.', 'error')
        return redirect(url_for('pool_page'))
    quiz, error = normalize_quiz(data)
    if error:
        flash(error, 'error')
        return redirect(url_for('pool_page'))

    pool = load_pool()
    pool_id = 'p' + str(random.randint(100000, 999999))
    while pool_id in pool:
        pool_id = 'p' + str(random.randint(100000, 999999))
    quiz['added_by'] = session.get('user')
    quiz['added_at'] = datetime.now().strftime('%d.%m.%Y %H:%M')
    quiz['added_ts'] = time.time()
    pool[pool_id] = quiz
    save_pool(pool)
    flash(f'Викторина «{quiz["title"]}» в пуле.', 'ok')
    return redirect(url_for('pool_page'))


@app.route("/pool/load-to-draft", methods=["POST"])
@login_required
def pool_load_to_draft():
    file = request.files.get('quiz_file')
    if not file or file.filename == '':
        flash('Выберите файл (.json).', 'error')
        return redirect(url_for('pool_page'))
    try:
        data = json.load(file.stream)
    except Exception:
        flash('Ошибка чтения файла.', 'error')
        return redirect(url_for('pool_page'))

    quiz, error = normalize_quiz(data)
    if error:
        flash(error, 'error')
        return redirect(url_for('pool_page'))

    draft_id = f"draft_{session.get('user', 'anon')}"
    pool = load_pool()
    quiz['added_by'] = session.get('user')
    quiz['added_at'] = datetime.now().strftime('%d.%m.%Y %H:%M')
    quiz['added_ts'] = time.time()
    pool[draft_id] = quiz
    save_pool(pool)
    flash('Файл загружен в конструктор. Проверьте и решите, что делать дальше.', 'ok')
    return redirect(url_for('create_quiz', draft=draft_id))


@app.route("/play-custom", methods=["POST"])
@login_required
def play_custom():
    file = request.files.get('quiz_file')
    if not file or file.filename == '':
        flash('Выберите файл (.json).', 'error')
        return redirect(url_for('pool_page'))
    try:
        data = json.load(file.stream)
    except Exception:
        flash('Ошибка чтения файла.', 'error')
        return redirect(url_for('pool_page'))

    quiz, error = normalize_quiz(data)
    if error:
        flash(error, 'error')
        return redirect(url_for('pool_page'))

    db = load_data()
    code = str(random.randint(1000, 9999))
    while code in db:
        code = str(random.randint(1000, 9999))

    db[code] = {
        "title": quiz['title'], "current_question_index": -1,
        "theme": quiz['theme'], "neon_color": quiz['neon_color'], "mode": quiz['mode'],
        "time_limit_seconds": quiz.get('time_limit_seconds', 30),
        "question_phase": "answering",
        "question_started_at": None, "question_started_index": None,
        "questions": [{**q, "id": i, "stats": [0] * len(q['options'])}
                       for i, q in enumerate(quiz['questions'], 1)],
        "connected_players": [], "results": {}, "host": session.get('user'), "code": code
    }
    save_data(db)
    flash(f'Игра запущена! Код для игроков: {code}', 'ok')
    return redirect(url_for('teacher_panel', quiz_id=code))


@app.route("/pool/<pool_id>/download")
@login_required
def pool_download(pool_id):
    quiz = load_pool().get(pool_id)
    if quiz is None:
        flash('Викторина не найдена.', 'error')
        return redirect(url_for('pool_page'))
    export = {
        "title": quiz['title'], "theme": quiz['theme'],
        "neon_color": quiz['neon_color'], "mode": quiz['mode'],
        "time_limit_seconds": quiz.get('time_limit_seconds', 30),
        "questions": [{"text": q['text'], "image": q['image'], "options": q['options'],
                       "correct": q['correct'], "explanation": q.get('explanation', ''),
                       "explanation_image": q.get('explanation_image')} for q in quiz['questions']]
    }
    safe_title = re.sub(r'[^\wА-Яа-яЁё -]', '', quiz['title']).strip().replace(' ', '_') or 'quiz'
    bio = io.BytesIO(json.dumps(export, ensure_ascii=False, indent=4).encode('utf-8'))
    return send_file(bio, as_attachment=True, download_name=f'{safe_title}.json', mimetype='application/json')


@app.route("/pool/<pool_id>/launch", methods=["POST"])
@login_required
def pool_launch(pool_id):
    quiz = load_pool().get(pool_id)
    if quiz is None:
        flash('Викторина не найдена.', 'error')
        return redirect(url_for('pool_page'))
    db = load_data()
    code = str(random.randint(1000, 9999))
    while code in db:
        code = str(random.randint(1000, 9999))
    db[code] = {
        "title": quiz['title'], "current_question_index": -1,
        "theme": quiz['theme'], "neon_color": quiz['neon_color'], "mode": quiz['mode'],
        "time_limit_seconds": quiz.get('time_limit_seconds', 30),
        "question_phase": "answering",
        "question_started_at": None, "question_started_index": None,
        "questions": [{**q, "id": i, "stats": [0] * len(q['options'])}
                       for i, q in enumerate(quiz['questions'], 1)],
        "connected_players": [], "results": {}, "host": session.get('user'), "code": code
    }
    save_data(db)
    # Если это был черновик — удаляем его
    if pool_id.startswith('draft_'):
        pool = load_pool()
        pool.pop(pool_id, None)
        save_pool(pool)
    flash(f'Викторина запущена! Код: {code}', 'ok')
    return redirect(url_for('teacher_panel', quiz_id=code))


@app.route("/pool/<pool_id>/publish", methods=["POST"])
@admin_required
def pool_publish(pool_id):
    if not pool_id.startswith('draft_'):
        flash('Это не черновик, публиковать нечего.', 'error')
        return redirect(url_for('pool_page'))
    pool = load_pool()
    draft = pool.pop(pool_id, None)
    if draft is None:
        flash('Черновик не найден.', 'error')
        return redirect(url_for('create_quiz'))
    real_id = 'p' + str(random.randint(100000, 999999))
    while real_id in pool:
        real_id = 'p' + str(random.randint(100000, 999999))
    draft['added_at'] = datetime.now().strftime('%d.%m.%Y %H:%M')
    draft['added_ts'] = time.time()
    pool[real_id] = draft
    save_pool(pool)
    flash(f'Викторина «{draft["title"]}» добавлена в общий пул.', 'ok')
    return redirect(url_for('pool_page'))


@app.route("/pool/<pool_id>/delete", methods=["POST"])
@admin_required
def pool_delete(pool_id):
    pool = load_pool()
    quiz = pool.pop(pool_id, None)
    if quiz:
        save_pool(pool)
        flash(f'Викторина «{quiz["title"]}» удалена.', 'ok')
    return redirect(url_for('pool_page'))


@app.route("/create", methods=["GET", "POST"])
@login_required
def create_quiz():
    if request.method == "POST":
        try:
            title = request.form.get('quiz_title', 'Без названия')
            q_count = int(request.form.get('questions_count', 1))
            chosen_theme = request.form.get('quiz_theme', 'modern')
            chosen_neon = request.form.get('quiz_neon_color', '#00ffff')
            chosen_mode = request.form.get('quiz_mode', 'classic')
            try:
                time_limit_seconds = int(request.form.get('time_limit_seconds', 30))
            except (TypeError, ValueError):
                time_limit_seconds = 30
            time_limit_seconds = max(5, min(time_limit_seconds, 300))

            questions_list = []
            for i in range(1, q_count + 1):
                q_text = request.form.get(f'question_text_{i}')
                if q_text:
                    image_file = request.files.get(f'q_image_{i}')
                    image_name = None
                    if image_file and image_file.filename != '':
                        image_name = compress_image_to_base64(image_file)

                    options = []
                    j = 1
                    while True:
                        opt = request.form.get(f'q_{i}_option_{j}')
                        if opt is None:
                            break
                        options.append(opt)
                        j += 1

                    try:
                        correct_idx = int(request.form.get(f'q_{i}_correct', 0))
                    except ValueError:
                        correct_idx = 0

                    explanation = request.form.get(f'q_explanation_{i}', '').strip()
                    expl_img_file = request.files.get(f'q_explanation_image_{i}')
                    expl_image_name = None
                    if expl_img_file and expl_img_file.filename != '':
                        expl_image_name = compress_image_to_base64(expl_img_file)


                    questions_list.append({
                        "id": i, "text": q_text, "image": image_name,
                        "options": options, "correct": correct_idx,
                        "explanation": explanation,
                        "explanation_image": expl_image_name
                    })
        except ValueError:
            flash('Ошибка в данных формы. Проверьте количество вопросов.', 'error')
            return redirect(url_for('create_quiz'))

        quiz_content = {
            "title": title, "theme": chosen_theme,
            "neon_color": chosen_neon, "mode": chosen_mode,
            "time_limit_seconds": time_limit_seconds, "questions": questions_list
        }

        # Сохраняем как ЧЕРНОВИК — в пул не пушим, игру не создаём.
        draft_id = f"draft_{session.get('user', 'anon')}"
        pool = load_pool()
        quiz_content['added_by'] = session.get('user')
        quiz_content['added_at'] = datetime.now().strftime('%d.%m.%Y %H:%M')
        quiz_content['added_ts'] = time.time()
        pool[draft_id] = quiz_content
        save_pool(pool)
        return render_template("create.html", step="done", pool_id=draft_id, quiz=quiz_content)

    # GET: если есть ?draft=<id> — восстанавливаем форму
    draft_id = request.args.get('draft')
    draft_data = None
    if draft_id:
        draft = load_pool().get(draft_id)
        if draft and draft_id.startswith('draft_') and draft.get('added_by') == session.get('user'):
            draft_data = draft
    return render_template("create.html", step="form",
                           draft_data=draft_data,
                           draft_id=draft_id if draft_data else None)


# ======================================================================
#  ИГРОВЫЕ СТРАНИЦЫ
# ======================================================================
@app.route("/q/<quiz_id>", methods=["GET", "POST"])
def student_join(quiz_id):
    db = load_data()
    quiz = session_or_none(db, quiz_id)
    if quiz is None:
        return "<h1>Викторина не найдена!</h1>", 404

    if request.method == "POST":
        username = request.form.get('username', 'Аноним').strip() or 'Аноним'
        session['username'] = username
        session['score'] = 0
        session['current_q_index'] = -1
        session.pop('last_answered_q', None)
        session.pop('last_selected_answer', None)
        session.pop('last_is_correct', None)
        set_wait_message(WAIT_DEFAULT_TITLE, WAIT_DEFAULT_SUBTITLE)

        if username not in db[quiz_id]['connected_players']:
            db[quiz_id]['connected_players'].append(username)
        if username not in db[quiz_id]['results']:
            db[quiz_id]['results'][username] = 0
        save_data(db)

        return redirect(url_for('student_wait_next', quiz_id=quiz_id))

    return render_template("start.html", quiz=quiz, quiz_id=quiz_id)


@app.route("/q/<quiz_id>/question", methods=["GET", "POST"])
def student_question(quiz_id):
    db = load_data()
    quiz = session_or_none(db, quiz_id)
    if quiz is None:
        return "<h1>Викторина не найдена!</h1>", 404

    clear_wait_message()

    questions = quiz['questions']
    teacher_q_idx = quiz['current_question_index']

    if teacher_q_idx == -1:
        return redirect(url_for('student_wait_next', quiz_id=quiz_id))
    if teacher_q_idx >= len(questions):
        return redirect(url_for('student_final', quiz_id=quiz_id))

    session['current_q_index'] = teacher_q_idx
    current_question = questions[teacher_q_idx]

    remaining_seconds = None
    if quiz.get('mode') == 'timed':
        started_at = quiz.get('question_started_at')
        started_index = quiz.get('question_started_index')
        if started_at is None or started_index != teacher_q_idx:
            db[quiz_id]['question_started_at'] = time.time()
            db[quiz_id]['question_started_index'] = teacher_q_idx
            save_data(db)
            started_at = db[quiz_id]['question_started_at']
        time_limit = int(quiz.get('time_limit_seconds', 30))
        remaining_seconds = max(0, int((started_at + time_limit) - time.time() + 0.999))
        if remaining_seconds <= 0 and request.method == 'GET':
            session['last_answered_q'] = teacher_q_idx
            set_timeout_wait_message(quiz, teacher_q_idx)
            return redirect(url_for('student_wait_next', quiz_id=quiz_id))

    if request.method == "POST":
        submitted_index = request.form.get('question_index')
        if submitted_index is not None and submitted_index != str(teacher_q_idx):
            return redirect(url_for('student_question', quiz_id=quiz_id))

        if quiz.get('mode') == 'educational' and quiz.get('question_phase', 'answering') == 'explanation':
            return redirect(url_for('student_explanation', quiz_id=quiz_id))

        if session.get('last_answered_q') == teacher_q_idx:
            if quiz.get('mode') == 'educational' and quiz.get('question_phase', 'answering') == 'explanation':
                return redirect(url_for('student_explanation', quiz_id=quiz_id))
            set_wait_message(WAIT_ANSWER_TITLE, WAIT_ANSWER_SUBTITLE)
            return redirect(url_for('student_wait_next', quiz_id=quiz_id))

        if quiz.get('mode') == 'timed' and remaining_seconds is not None and remaining_seconds <= 0:
            session['last_answered_q'] = teacher_q_idx
            set_timeout_wait_message(quiz, teacher_q_idx)
            return redirect(url_for('student_wait_next', quiz_id=quiz_id))

        user_choice = request.form.get('answer')
        selected_answer = None
        is_correct = False
        if user_choice is not None:
            try:
                user_choice = int(user_choice)
                if 0 <= user_choice < len(current_question['stats']):
                    selected_answer = current_question['options'][user_choice]
                    is_correct = user_choice == current_question['correct']
                    if is_correct:
                        session['score'] = session.get('score', 0) + 1
                    db[quiz_id]['questions'][teacher_q_idx]['stats'][user_choice] += 1
                    db[quiz_id]['results'][session.get('username', 'Аноним')] = session.get('score', 0)
                    save_data(db)
            except (TypeError, ValueError):
                pass

        session['last_answered_q'] = teacher_q_idx
        session['last_selected_answer'] = selected_answer
        session['last_is_correct'] = is_correct

        if quiz.get('mode') == 'educational':
            if quiz.get('question_phase', 'answering') == 'explanation':
                return redirect(url_for('student_explanation', quiz_id=quiz_id))
            set_wait_message(WAIT_ANSWER_TITLE, WAIT_ANSWER_SUBTITLE)
            return redirect(url_for('student_wait_next', quiz_id=quiz_id))

        set_wait_message(WAIT_ANSWER_TITLE, WAIT_ANSWER_SUBTITLE)
        return redirect(url_for('student_wait_next', quiz_id=quiz_id))

    return render_template("question.html", quiz=quiz, question=current_question,
                           q_num=teacher_q_idx + 1, total_q=len(questions),
                           quiz_id=quiz_id, remaining_seconds=remaining_seconds)


@app.route("/q/<quiz_id>/explanation")
def student_explanation(quiz_id):
    db = load_data()
    quiz = session_or_none(db, quiz_id)
    if quiz is None:
        return "<h1>Викторина не найдена!</h1>", 404

    questions = quiz.get('questions') or []
    teacher_q_idx = quiz.get('current_question_index', -1)

    # Границы: игра ещё не стартовала или уже завершена.
    if teacher_q_idx < 0:
        return redirect(url_for('student_wait_next', quiz_id=quiz_id))
    if teacher_q_idx >= len(questions):
        return redirect(url_for('student_final', quiz_id=quiz_id))

    mode = quiz.get('mode')
    phase = quiz.get('question_phase', 'answering')

    # Страница объяснения существует только в educational-режиме
    # и только когда ведущий уже перевёл фазу в 'explanation'.
    # В остальных случаях возвращаем игрока на текущий вопрос —
    # оттуда он либо ответит заново (если ещё не отвечал),
    # либо уедет на wait.html (если ответ уже отправлен).
    if mode != 'educational' or phase != 'explanation':
        return redirect(url_for('student_question', quiz_id=quiz_id))

    session['current_q_index'] = teacher_q_idx
    current_question = questions[teacher_q_idx]

    # Что именно игрок ответил на ЭТОТ вопрос.
    #
    # last_answered_q — 0-based индекс вопроса, на который игрок уже
    # отправил ответ. Если он не совпадает с текущим — игрок этот вопрос
    # пропустил, и last_selected_answer / last_is_correct остались
    # с прошлого вопроса. Именно этот случай раньше протекал в шаблон.
    answered_this_q = (session.get('last_answered_q') == teacher_q_idx)

    if answered_this_q:
        selected_answer = session.get('last_selected_answer')
        is_correct = bool(session.get('last_is_correct', False))
    else:
        selected_answer = None
        is_correct = False

    if not selected_answer:
        selected_answer = '—'

    # Безопасно достаём правильный ответ (защита от битых данных).
    options = current_question.get('options') or []
    try:
        correct_idx = int(current_question.get('correct', 0))
    except (TypeError, ValueError):
        correct_idx = 0
    if 0 <= correct_idx < len(options):
        correct_answer = options[correct_idx]
    else:
        correct_answer = '—'

    return render_template(
        'explanation.html',
        quiz=quiz,
        question=current_question,
        quiz_id=quiz_id,
        q_num=teacher_q_idx + 1,
        total_q=len(questions),
        selected_answer=selected_answer,
        is_correct=is_correct,
        correct_answer=correct_answer,
    )


@app.route("/q/<quiz_id>/wait")
def student_wait_next(quiz_id):
    db = load_data()
    quiz = session_or_none(db, quiz_id)
    if quiz is None:
        return "<h1>Викторина не найдена!</h1>", 404

    questions = quiz.get('questions') or []
    current_q = quiz.get('current_question_index', -1)

    if current_q >= len(questions):
        return redirect(url_for('student_final', quiz_id=quiz_id))

    session_q_idx = session.get('current_q_index', -1)

    if (quiz.get('mode') == 'timed' and 0 <= current_q < len(questions)
            and session_q_idx == current_q
            and session.get('last_answered_q') != current_q):
        started_at = quiz.get('question_started_at')
        if started_at is not None and quiz.get('question_started_index') == current_q:
            try:
                limit = int(quiz.get('time_limit_seconds', 30))
            except (TypeError, ValueError):
                limit = 30
            remaining = max(0, int((started_at + limit) - time.time() + 0.999))
            if remaining <= 0:
                session['last_answered_q'] = current_q
                set_timeout_wait_message(quiz, current_q)

    if current_q != session_q_idx:
        return redirect(url_for('student_question', quiz_id=quiz_id))

    if (quiz.get('mode') == 'educational'
            and quiz.get('question_phase', 'answering') == 'explanation'
            and current_q == session_q_idx):
        return redirect(url_for('student_explanation', quiz_id=quiz_id))

    wait_title = session.get('wait_title') or WAIT_DEFAULT_TITLE
    wait_subtitle = session.get('wait_subtitle') or WAIT_DEFAULT_SUBTITLE

    return render_template("wait.html", quiz_id=quiz_id,
                           current_q_idx=session_q_idx, quiz=quiz,
                           wait_title=wait_title, wait_subtitle=wait_subtitle)


@app.route("/api/status/<quiz_id>")
def get_quiz_status(quiz_id):
    db = load_data()
    quiz = session_or_none(db, quiz_id)
    if quiz is None:
        return jsonify({"status": "error"}), 404
    current_q = quiz['current_question_index']
    current_stats = []
    if 0 <= current_q < len(quiz['questions']):
        current_stats = quiz['questions'][current_q]['stats']

    remaining_seconds = None
    if quiz.get('mode') == 'timed' and 0 <= current_q < len(quiz['questions']):
        started_at = quiz.get('question_started_at')
        if started_at is not None and quiz.get('question_started_index') == current_q:
            remaining_seconds = max(0, int((started_at + int(quiz.get('time_limit_seconds', 30))) - time.time() + 0.999))

    return jsonify({
        "current_question_index": current_q,
        "total_questions": len(quiz['questions']),
        "players": quiz['connected_players'],
        "stats": current_stats,
        "remaining_seconds": remaining_seconds,
        "time_limit_seconds": quiz.get('time_limit_seconds', 30) if quiz.get('mode') == 'timed' else None,
        "mode": quiz.get('mode'),
        "question_phase": quiz.get('question_phase', 'answering')
    })


@app.route("/q/<quiz_id>/final")
def student_final(quiz_id):
    db = load_data()
    quiz = session_or_none(db, quiz_id)
    if quiz is None:
        return "<h1>Викторина не найдена!</h1>", 404

    results = quiz.get('results', {})
    sorted_results = sorted(results.items(), key=lambda x: x[1], reverse=True)

    username = session.get('username')
    student_view = username is not None and username in results
    final_score = results.get(username, 0) if student_view else 0

    if student_view:
        return render_template("results.html", quiz=quiz, quiz_id=quiz_id,
                               sorted_results=sorted_results, student_view=True, my_score=final_score)
    return render_template("results.html", quiz=quiz, quiz_id=quiz_id,
                           sorted_results=sorted_results, student_view=False)


@app.route("/t/<quiz_id>", methods=["GET", "POST"])
@login_required
def teacher_panel(quiz_id):
    db = load_data()
    quiz = session_or_none(db, quiz_id)
    if quiz is None:
        return "<h1>Панель управления не найдена!</h1>", 404

    rec = get_user_record()
    if quiz.get('host') != session.get('user') and rec[1]['role'] != 'admin':
        flash('У вас нет прав управлять этой игрой.', 'error')
        return redirect(url_for('pool_page'))

    current_q = quiz['current_question_index']
    total_q = len(quiz['questions'])
    mode = quiz.get('mode')
    phase = quiz.get('question_phase', 'answering')

    if request.method == "POST":
        # В educational-режиме на фазе сбора ответов кнопка показывает объяснение,
        # но не переводит на следующий вопрос.
        if current_q >= 0 and mode == 'educational' and phase == 'answering':
            db[quiz_id]['question_phase'] = 'explanation'
            save_data(db)
            return redirect(url_for('teacher_panel', quiz_id=quiz_id))

        if current_q < total_q - 1:
            db[quiz_id]['current_question_index'] += 1
            if db[quiz_id].get('mode') == 'educational':
                db[quiz_id]['question_phase'] = 'answering'
            if db[quiz_id].get('mode') == 'timed':
                db[quiz_id]['question_started_at'] = time.time()
                db[quiz_id]['question_started_index'] = db[quiz_id]['current_question_index']
            save_data(db)
            return redirect(url_for('teacher_panel', quiz_id=quiz_id))
        else:
            db[quiz_id]['current_question_index'] = total_q
            db[quiz_id]['question_started_at'] = None
            db[quiz_id]['question_started_index'] = None
            save_data(db)
            sorted_results = sorted(quiz['results'].items(), key=lambda item: item[1], reverse=True)
            return render_template("results.html", quiz=quiz, quiz_id=quiz_id,
                                   sorted_results=sorted_results, student_view=False)

    if current_q >= total_q:
        sorted_results = sorted(quiz['results'].items(), key=lambda item: item[1], reverse=True)
        return render_template("results.html", quiz=quiz, quiz_id=quiz_id,
                               sorted_results=sorted_results, student_view=False)

    if current_q == -1:
        primary_button_text = "ЗАПУСТИТЬ ВИКТОРИНУ"
    elif mode == 'educational':
        if quiz.get('question_phase', 'answering') == 'answering':
            primary_button_text = "Показать объяснение"
        else:
            primary_button_text = "Следующий вопрос" if current_q < total_q - 1 else "Завершить викторину"
    else:
        primary_button_text = (
            "ПЕРЕЙТИ НА СЛЕДУЮЩИЙ ВОПРОС"
            if current_q < total_q - 1
            else "ЗАВЕРШИТЬ ВИКТОРИНУ И ПОКАЗАТЬ РЕЗУЛЬТАТЫ"
        )

    return render_template("teacher.html", quiz=quiz, current_q=current_q,
                           total_q=total_q, quiz_id=quiz_id,
                           primary_button_text=primary_button_text)


def get_lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return '127.0.0.1'


if __name__ == "__main__":
    PORT = 4252
    print('=' * 50)
    print('  Викторина запущена!')
    print(f'    http://127.0.0.1:{PORT}')
    print(f'    Сеть: http://{get_lan_ip()}:{PORT}')
    print('=' * 50)
    app.run(host='0.0.0.0', port=PORT, debug=True)
