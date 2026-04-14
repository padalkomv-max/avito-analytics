# Анализ выдачи Avito

Веб-приложение на Flask: по ссылке на страницу поиска Avito подгружает HTML первой страницы, собирает метрики (число объявлений, продвинутые позиции, топ заголовков) и показывает таблицу в браузере; экспорт в CSV. Данные таблицы хранятся в сессии (без БД).

## Локальный запуск

```bash
python -m venv .venv
```

**Windows:** `.venv\Scripts\activate`  
**Linux/macOS:** `source .venv/bin/activate`

```bash
pip install -r requirements.txt
python app.py
```

Откройте в браузере адрес из вывода (по умолчанию `http://127.0.0.1:5001/`). Порт и хост можно задать переменными `PORT` и `HOST`.

## Деплой на Render (Web Service)

1. Репозиторий с этим проектом подключите к Render как **Web Service**, окружение **Python**.
2. **Build command:** `pip install -r requirements.txt`
3. **Start command:** `gunicorn --bind 0.0.0.0:$PORT app:app`  
   (если используете `Procfile` из репозитория, Render подхватит его сам.)
4. В **Environment** добавьте **`SECRET_KEY`** — случайная длинная строка (чтобы сессии не сбрасывались при каждом деплое).

После деплоя будет доступна публичная ссылка вида `https://<имя-сервиса>.onrender.com`.
