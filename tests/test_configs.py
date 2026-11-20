"""volttrontesting.configs: AgentSpec."""
from volttrontesting.configs import AgentSpec


def test_agent_spec_defaults():
    spec = AgentSpec('volttron-platform-driver', 'platform.driver', 'driver')
    assert spec.config is None
