import unittest
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError, SQLAlchemyError, TimeoutError
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.main import app


class MonitoringTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        # Exercise the actual probe SQL without requiring a PostgreSQL server.
        database = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.addCleanup(database.dispose)
        self.enterContext(patch("app.health.engine", database))
        # Monitoring clients do not need a login cookie or an Origin header.
        self.client = await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=app),
            base_url=settings.app_origin,
        ))

    async def test_health_remains_available_during_a_database_outage(self) -> None:
        with patch("app.health.engine.connect", side_effect=SQLAlchemyError("offline")) as connect:
            response = await self.client.get("/api/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})
        self.assertEqual(response.headers["cache-control"], "no-store")
        connect.assert_not_called()

    async def test_ready_checks_a_database_connection(self) -> None:
        response = await self.client.get("/api/ready")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"status": "ready", "database": "connected"})
        self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_ready_reports_connection_failures_without_exposing_details(self) -> None:
        for error in (
            OperationalError("SELECT 1", {}, RuntimeError("private database credentials")),
            TimeoutError("private database credentials"),
        ):
            with self.subTest(error=type(error).__name__):
                with patch("app.health.engine.connect", side_effect=error):
                    response = await self.client.get("/api/ready")

                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json(), {"status": "not_ready", "database": "unavailable"})
                self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_ready_reports_query_failures_and_recovers(self) -> None:
        with patch("app.health.engine.connect") as connect:
            connection = connect.return_value.__enter__.return_value
            connection.execute.side_effect = SQLAlchemyError("private database credentials")
            unavailable = await self.client.get("/api/ready")

        self.assertEqual(unavailable.status_code, 503)
        self.assertEqual(unavailable.json(), {"status": "not_ready", "database": "unavailable"})
        self.assertEqual(unavailable.headers["cache-control"], "no-store")
        recovered = await self.client.get("/api/ready")
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(recovered.json(), {"status": "ready", "database": "connected"})

    async def test_openapi_documents_monitoring_responses(self) -> None:
        response = await self.client.get("/openapi.json")
        self.assertEqual(response.status_code, 200)
        schema = response.json()
        paths = schema["paths"]
        self.assertIn("/api/health", paths)
        self.assertIn("/api/ready", paths)
        self.assertIn("503", paths["/api/ready"]["get"]["responses"])
