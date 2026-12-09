python -m venv venv
source venv/bin/activate  # Windows නම්: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env      # .env file එකට ඔබේ API keys දමන්න
uvicorn app.main:app --reload --port 8000