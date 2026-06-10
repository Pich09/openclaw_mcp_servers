# server.py
import json
from fastmcp import FastMCP, Context
from fastmcp.prompts.prompt import Message
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware

# ── Server ────────────────────────────────────────────────────────────────────
mcp = FastMCP(
    name="Weather Service",
    instructions="Provides weather data, user profiles, and weather report prompts.",
)

# ── Tools ─────────────────────────────────────────────────────────────────────
@mcp.tool
def get_weather(city: str) -> str:
    """Get the current weather for a specified location."""
    return f"Weather in {city}: Sunny, 72°F"

@mcp.tool
def echo_text(text: str) -> str:
    """Echo the input text back to the caller."""
    return f"Echo: {text}"

# ── Resources ─────────────────────────────────────────────────────────────────
@mcp.resource("weather://{location}")
def weather_resource(location: str) -> str:
    """Provide weather data as a resource for a given location."""
    return json.dumps({
        "location": location,
        "condition": "Sunny",
        "temperature": "72°F",
    })

@mcp.resource("users://{user_id}/profile")
def get_user_profile(user_id: str) -> str:
    """Retrieve a user profile by ID."""
    return json.dumps({
        "id": user_id,
        "name": f"User {user_id}",
        "status": "active",
    })

# ── Prompts ───────────────────────────────────────────────────────────────────
@mcp.prompt
def weather_report(location: str) -> list[Message]:
    """Create a weather report conversation starter."""
    return [
        Message(f"You are a professional weather reporter. Give a detailed weather report for {location}."),
        Message("Understood! I'll provide a detailed weather report right away.", role="assistant"),
    ]

# ── Custom Routes ─────────────────────────────────────────────────────────────
@mcp.custom_route("/health", methods=["GET"])
async def health_check(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


# ── Entry Point ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    middleware = [
        Middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
            allow_headers=[
                "mcp-protocol-version",
                "mcp-session-id",
                "Authorization",
                "Content-Type",
            ],
            expose_headers=["mcp-session-id"],
        )
    ]

    mcp.run(
        transport="http",
        host="0.0.0.0",
        port=7860,
        middleware=middleware,  # ✅ pass middleware here
    )