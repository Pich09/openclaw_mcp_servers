# main.py
from fastapi import FastAPI

app = FastAPI()

@app.get("/weather")
def get_weather(location: str):
    return {"location": location, "weather": "Sunny, 72°F"}