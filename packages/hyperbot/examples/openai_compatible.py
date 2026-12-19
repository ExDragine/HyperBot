"""Construction only. The host decides when to make network requests."""

from hyperbot import Atlas
from hyperbot.adapters.openai import OpenAIModel


def create_agent(endpoint, planning_model, review_model, credential, authorize):
    def model(name):
        return OpenAIModel(base_url=endpoint, model=name, api_key=credential)

    return Atlas(
        authorize=authorize,
        model=model(planning_model),
        review_model=model(review_model),
        model_version=f"{planning_model}/{review_model}",
    )
