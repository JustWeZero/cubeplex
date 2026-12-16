"""Private CA trust for deployment-bound multi-agent requests only."""

import ssl

import httpx

from cubeplex.config import config


def multi_agent_ssl_context() -> ssl.SSLContext:
    context = httpx.create_ssl_context(trust_env=False)
    ca_file = config.get("multi_agent.ca_file")
    if ca_file is not None:
        if not isinstance(ca_file, str) or not ca_file.strip():
            raise ValueError("multi_agent.ca_file must be a PEM file path")
        context.load_verify_locations(cafile=ca_file)
    return context
