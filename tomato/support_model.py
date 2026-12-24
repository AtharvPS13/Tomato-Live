"""Manual Gemini function calling. Only canonical questions and public tool fields cross here."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from google.genai import types

QUESTIONS = {
    "get_order_snapshot": "Where is my order?",
    "explain_delay": "Why is it late?",
}


class InvalidReply(Exception):
    pass


class Gemini:
    def __init__(self, key: str, model: str) -> None:
        from google import genai
        from google.genai import types

        self.model = model
        self.client = genai.Client(
            api_key=key,
            http_options=types.HttpOptions(
                timeout=3000, retry_options=types.HttpRetryOptions(attempts=1)
            ),
        )

    async def close(self) -> None:
        await self.client.aio.aclose()
        self.client.close()

    async def select(self, question: str) -> types.Content:
        from google.genai import types

        declarations = [
            types.FunctionDeclaration(name=name, description=f"Answer: {prompt}")
            for name, prompt in QUESTIONS.items()
        ]
        response = await self.client.aio.models.generate_content(
            model=self.model,
            contents=question,
            config=types.GenerateContentConfig(
                tools=[types.Tool(function_declarations=declarations)],
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                tool_config=types.ToolConfig(
                    function_calling_config=types.FunctionCallingConfig(
                        mode=types.FunctionCallingConfigMode.ANY,
                        allowed_function_names=list(QUESTIONS),
                    )
                ),
                max_output_tokens=256,
            ),
        )
        if not response.candidates or len(response.candidates) != 1:
            raise InvalidReply
        content = response.candidates[0].content
        if not content or content.role != "model":
            raise InvalidReply
        return content

    async def finish(
        self, question: str, selection: types.Content, result: dict[str, object]
    ) -> bool:
        # Preserve the signed call in the conversation. Only layout is model-controlled.
        from google.genai import types

        if not selection.parts or not (call := selection.parts[0].function_call):
            raise InvalidReply
        response = await self.client.aio.models.generate_content(
            model=self.model,
            contents=[
                types.UserContent(parts=[types.Part(text=question)]),
                selection,
                types.Content(
                    role="user",
                    parts=[
                        types.Part(
                            function_response=types.FunctionResponse(
                                id=call.id, name=call.name, response=result
                            )
                        )
                    ],
                ),
            ],
            config=types.GenerateContentConfig(
                system_instruction=(
                    "Choose which to present first: STATUS or ETA. "
                    "Use STATUS if there is no ETA. Return only one word."
                ),
                max_output_tokens=128,
            ),
        )
        if response.function_calls or not response.text:
            raise InvalidReply
        first = response.text.strip()
        if first not in ("STATUS", "ETA"):
            raise InvalidReply
        return first == "ETA"
