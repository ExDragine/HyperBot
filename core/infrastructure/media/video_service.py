"""Shared video generation entry point."""

from core.providers.openai.videos import MediaReference, VideoGenerationResult, generate_video

__all__ = ["MediaReference", "VideoGenerationResult", "generate_video"]
