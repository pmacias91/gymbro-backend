# Gymbro Backend

API con Django REST Framework. Requiere Python 3.13.

Desde esta carpeta, en PowerShell:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements/local.txt
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py runserver
```

Documentación de la API: http://127.0.0.1:8000/api/docs/

No hace falta crear un `.env` para desarrollo local.
