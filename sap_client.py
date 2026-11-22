import os
import httpx
from dotenv import load_dotenv

load_dotenv()

SAP_API_KEY = os.getenv("SAP_API_KEY")
SAP_BASE_URL = os.getenv("SAP_BASE_URL")


async def call_sap_api(endpoint: str, params: dict = None):

    if not SAP_API_KEY or not SAP_BASE_URL:
        raise ValueError("SAP API configuration is missing")

    url = f"{SAP_BASE_URL.rstrip('/')}/{endpoint.lstrip('/')}"

    headers = {
        "APIKey": SAP_API_KEY,
        "DataServiceVersion": "2.0",
        "Accept": "application/json"
    }

    async with httpx.AsyncClient(timeout=30) as client:

        response = await client.get(
            url,
            headers=headers,
            params=params
        )

        response.raise_for_status()

        return response.json()