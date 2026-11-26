# SmartFit — Agentic AI-Powered Personal Fitness Coach

SmartFit is a webcam-based fitness application that combines real-time pose estimation, exercise tracking and AI-assisted coaching. It is intended for educational and general fitness use, not clinical assessment.

## Features

- Real-time exercise detection, repetition counting and form feedback for squats, push-ups, biceps curls, lunges and shoulder presses.
- Custom workout plans, per-set targets, rest intervals and progress tracking.
- Google sign-in, personal dashboards, activity history and scheduling.
- AI coaching with text and optional voice interaction.
- Exercise recommendations, optional email notifications and workout reminders.

## Technology stack

Python 3.11, Streamlit, MediaPipe, OpenCV, WebRTC, FastAPI, SQLite, HTML, CSS and JavaScript. Groq, YouTube and Gmail integrations are optional or require separate configuration.

## Project structure

```text
LandingPage/       Static website, images and public assistant
Main App/          Streamlit application, API and background worker
  detectors/       Exercise-specific detection logic
  ml_models/       MediaPipe pose model
  services/        Coaching, authentication, persistence and UI
  static/          Application assets
  .streamlit/     Streamlit configuration and secrets template
ops/              Example reverse-proxy configuration
Dockerfile
compose.yaml
```

## Local setup (Windows)

Install Python 3.11, then download or clone this repository. Open PowerShell in the repository root and run:

```powershell
py -3.11 -m venv .venv
& ".\\.venv\\Scripts\\python.exe" -m pip install --upgrade pip
& ".\\.venv\\Scripts\\python.exe" -m pip install -c "Main App\\requirements-windows-py311.lock.txt" -r "Main App\\requirements.txt"
```

Create local configuration files from the supplied templates if they do not already exist:

```powershell
if (!(Test-Path "Main App\\.env")) {
    Copy-Item "Main App\\.env.example" "Main App\\.env"
}
if (!(Test-Path "Main App\\.streamlit\\secrets.toml")) {
    Copy-Item "Main App\\.streamlit\\secrets.toml.example" "Main App\\.streamlit\\secrets.toml"
}
```

Edit the local configuration before starting the application. Never commit your credentials.

### Google sign-in

Google OAuth configuration is required to use the signed-in application. Create a Web application OAuth client in Google Cloud, configure its consent screen, and add `http://localhost:8501/oauth2callback` as an authorized redirect URI. Add yourself as a test user if required.

Fill the `[auth]` section of `Main App/.streamlit/secrets.toml` using your own credentials and the template. Generate a private cookie secret using:

```powershell
& ".\\.venv\\Scripts\\python.exe" -c "import secrets; print(secrets.token_urlsafe(48))"
```

Use the same hostname in the browser and OAuth redirect configuration. For more information, see the [Streamlit Google authentication guide](https://docs.streamlit.io/develop/tutorials/authentication/google).

### Optional integrations

Configure the relevant settings in `Main App/.env` or the supported Streamlit secrets sections:

| Setting | Purpose |
| --- | --- |
| `GROQ_API_KEY`, `GROQ_MODEL` | AI model integration |
| `YOUTUBE_API_KEY` | YouTube exercise resources |
| `SMARTFIT_APP_URL` | Application URL |
| `SMARTFIT_CORS_ORIGINS` | Allowed landing-page origins |
| `SMARTFIT_DB_PATH` | Private SQLite database location |
| `SMARTFIT_MAIL_TRANSPORT` | Mail transport (`none`, `gmail` or `smtp`) |
| `GMAIL_SENDER_CLIENT_ID`, `GMAIL_SENDER_CLIENT_SECRET`, `GMAIL_SENDER_REFRESH_TOKEN` | Owner-authorized Gmail sender |
| `GMAIL_APP_PASSWORD` | Optional Gmail SMTP authentication |
| `SMARTFIT_REMINDERS_ENABLED` | Enable reminders when the worker is running |

Use your own authorized sender account for email delivery. Leave mail disabled if it is not configured. The landing page's `config.js` must contain public URLs only.

## Run SmartFit

Open three PowerShell terminals, each initially in the repository root.

**Terminal 1 — landing page**

```powershell
& ".\\.venv\\Scripts\\python.exe" -m http.server 8000 --bind 127.0.0.1 --directory LandingPage
```

**Terminal 2 — public API**

```powershell
Set-Location "Main App"
& "..\\.venv\\Scripts\\python.exe" -m uvicorn public_api:app --host 127.0.0.1 --port 8001 --no-access-log
```

**Terminal 3 — main application**

```powershell
Set-Location "Main App"
& "..\\.venv\\Scripts\\python.exe" -m streamlit run main.py --server.address 127.0.0.1 --server.port 8501
```

| Service | Address |
| --- | --- |
| Landing page | http://localhost:8000 |
| Main application | http://localhost:8501 |
| API health | http://localhost:8001/health |

For optional email and workout reminders, start the worker in a fourth terminal from the repository root:

```powershell
Set-Location "Main App"
& "..\\.venv\\Scripts\\python.exe" worker.py
```

The application includes SQLite schema initialization logic. The distribution excludes existing user databases and private credentials.

## Docker deployment (optional)

After creating and configuring the local `.env` and Streamlit secrets files, run from the repository root:

```powershell
docker compose --env-file "./Main App/.env" up --build -d
```

The Compose configuration includes the application, public API, landing page and worker. It uses a persistent SQLite volume shared by the application and worker. For public deployment, use HTTPS, configure the public URLs and exact CORS origins, and update Google OAuth redirect URIs. An example reverse-proxy configuration is provided in `ops/`.

## Troubleshooting

- **Google login unavailable:** check OAuth credentials, redirect URI and consent-screen test users.
- **Camera or microphone unavailable:** grant browser permissions and use localhost or HTTPS.
- **Assistant unavailable:** verify the API is running and check the provider configuration and quotas.
- **Reminders unavailable:** check sender authorization, reminder settings and the background worker.

## Privacy and limitations

The distribution does not include previous users' data. Keep real secrets, tokens and databases private. Pose-based feedback depends on camera angle, visibility and lighting and is not a medical assessment. External AI, speech, authentication and email services depend on their respective availability and configuration.
