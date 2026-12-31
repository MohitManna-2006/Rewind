"""Browser test server with a mock Groq transport and the real Rewind HTTP application."""

import json
from time import sleep

from test_live import AMBIGUOUS, CONFLICT, LESS, OVERRIDE, raw_recommendation
from rewind.agent import LiveAgentError, GroqRefundAgent
from rewind.providers import ProviderConfig, SimulatedRefundProvider
from run import create_server


class MockTransportAgent(GroqRefundAgent):
    def request(self, body):
        message = json.loads(json.loads(body)["input"])["customer_message"]
        if message.startswith("Mock access denied."):
            raise LiveAgentError(502, "Mock provider denied GROQ_API_KEY access.")
        if message.startswith("Mock timeout."):
            raise LiveAgentError(504, "The live check timed out. Try again.", retryable=True,
                                 public_message="The live check timed out. Try again.")
        if message.startswith("Mock slow check."):
            sleep(0.8)
        if message in (AMBIGUOUS, CONFLICT, OVERRIDE):
            return raw_recommendation(message, amount=None, category="ambiguous", escalate=True)
        if "I ordered veggie. Got a beef burrito." in message:
            return raw_recommendation(message, amount=500)
        if "Hi, I ordered a veggie burrito but got beef." in message:
            return raw_recommendation(message, amount=400)
        return raw_recommendation(message, amount=400 if message == LESS else 1000)


if __name__ == "__main__":
    with create_server(
        0,
        agent=MockTransportAgent("mock-provider-only"),
        provider=SimulatedRefundProvider(),
        provider_config=ProviderConfig(mode="simulated"),
    ) as server:
        print(server.server_port, flush=True)
        server.serve_forever()
