"""Ingestion context: EPUB file -> BookSource (stream of Blocks)."""

from epub_translator.ingestion.epub_reader import EpubBook
from epub_translator.ingestion.errors import IngestionError

__all__ = ["EpubBook", "IngestionError"]
