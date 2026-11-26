FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /opt/smartfit
RUN apt-get update && apt-get install -y --no-install-recommends libglib2.0-0 libgl1 && rm -rf /var/lib/apt/lists/*
COPY ["Main App/requirements.txt", "requirements.txt"]
RUN pip install --no-cache-dir -r requirements.txt
COPY ["Main App/", "./"]
COPY ["LandingPage/index.html", "LandingPage/chat.css", "LandingPage/chat-widget.js", "/opt/LandingPage/"]
RUN useradd --create-home smartfit && mkdir /data && chown smartfit:smartfit /data
USER smartfit
EXPOSE 8501
CMD ["python", "-m", "streamlit", "run", "main.py", "--server.address=0.0.0.0", "--server.headless=true"]
