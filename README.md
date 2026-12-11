# Dharan Bulls FC

Single-service Flask football club website. Editorial visual direction inspired by Inter Milan's official website, with original Dharan Bulls branding. Flask serves all pages and admin routes.

Run: `pip install -r requirements.txt && python app.py`

Admin: `/admin`. Set `ADMIN_USER`, `ADMIN_PASSWORD`, `SECRET_KEY`, `DATABASE_PATH`. SQLite tables initialize automatically. Use persistent disk storage for SQLite on Render.

Health: `/api/health`.
