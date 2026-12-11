"""modscraper - a modular web scraper.

Core idea: a single JSON job spec describes *what* to fetch, *how* to fetch it,
*what* to extract and *where* to write it. Fetching is done by Crawlee; extractors
and exporters are small plugins registered in :mod:`modscraper.registry`.
"""

__version__ = "0.1.0"
