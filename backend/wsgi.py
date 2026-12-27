# backend/app.py
from app import create_app
from dotenv import load_dotenv
import os

# Load environment variables from .env
load_dotenv()

app = create_app()
app.config['JSON_AS_ASCII'] = False

if __name__ == "__main__":
    port = int(os.getenv('PORT', 5000))
    # CHANGED: was 0.0.0.0, which let any device on the Wi-Fi reach the debug server.
    app.run(host='127.0.0.1', port=port, debug=True)
