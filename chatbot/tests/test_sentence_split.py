# ############################
# # SENTENCE BUFFER TESTS #####
# ############################
"""§5: sentence buffering between the streaming LLM and TTS.

A wrong split costs a robotic pause (e.g. speaking "Dr" then "Smith"), so the
boundary rules — decimals, initials, abbreviations, domain names — are tested
explicitly here. force_flush is the safety valve for pathological run-ons.
"""
import voice_ws
from voice_ws import split_sentence, force_flush


class TestSplitSentence:
    def test_simple_sentence(self):
        assert split_sentence("Hello world. How are you?") == ("Hello world.", "How are you?")

    def test_question_and_exclamation_boundaries(self):
        assert split_sentence("Really? Yes! Next.") == ("Really?", "Yes! Next.")
        # split on the first available boundary: "Yes!" ends a sentence too
        assert split_sentence("Really? Yes!")[0] == "Really?"

    def test_decimal_is_not_a_boundary(self):
        # "3.5" must not split mid-number
        sentence, rest = split_sentence("He scored 3.5. Nice.")
        assert sentence == "He scored 3.5."
        assert rest == "Nice."

    def test_single_letter_initial_not_a_boundary(self):
        sentence, rest = split_sentence("J. Doe joined in 2021. He builds voice AI.")
        assert sentence == "J. Doe joined in 2021."
        assert rest == "He builds voice AI."

    def test_abbreviation_not_a_boundary(self):
        sentence, rest = split_sentence("Dr. Smith leads the team. He ships fast.")
        assert sentence == "Dr. Smith leads the team."
        assert rest == "He ships fast."

    def test_eg_ie_not_a_boundary(self):
        sentence, rest = split_sentence("He uses tools, e.g. FastAPI. He builds RAG.")
        assert sentence == "He uses tools, e.g. FastAPI."
        assert rest == "He builds RAG."

    def test_domain_name_not_a_boundary(self):
        # "example.com" — dot not followed by whitespace is never a boundary
        sentence, rest = split_sentence("His site is example.com. Visit it.")
        assert sentence == "His site is example.com."
        assert rest == "Visit it."

    def test_ellipsis_partial(self):
        # "..." dots have no whitespace between them — only the final one (with
        # trailing space) can end a sentence
        sentence, rest = split_sentence("Hmm... okay.")
        assert sentence == "Hmm... okay."

    def test_newline_is_a_boundary(self):
        assert split_sentence("Line one\nLine two") == ("Line one", "Line two")

    def test_no_boundary_returns_none(self):
        assert split_sentence("hello world, no punctuation") == (None, "hello world, no punctuation")

    def test_final_punctuation_needs_following_text(self):
        # a bare trailing "." cannot be split off with nothing after it — the
        # producer flushes the remainder at stream end instead
        assert split_sentence("Wait.") == (None, "Wait.")

    def test_order_preserved_across_repeated_calls(self):
        # the producer loop feeds remainder back in — order must never shuffle
        buf = "First. Second. Third."
        out = []
        while True:
            sentence, buf = split_sentence(buf)
            if sentence is None:
                break
            out.append(sentence)
        assert out == ["First.", "Second."]


class TestForceFlush:
    def test_short_buffer_untouched(self, monkeypatch):
        monkeypatch.setattr(voice_ws, "TTS_SENTENCE_MAX_CHARS", 50)
        assert force_flush("a short line") == (None, "a short line")

    def test_runon_flushes_at_word_boundary(self, monkeypatch):
        monkeypatch.setattr(voice_ws, "TTS_SENTENCE_MAX_CHARS", 40)
        buf = " ".join(["word"] * 30)  # 149 chars, no punctuation
        sentence, rest = force_flush(buf)
        assert sentence is not None
        assert sentence.split()[-1] == "word"
        assert rest.startswith("word")
        assert " ".join([sentence, rest]).split() == buf.split()  # nothing lost

    def test_single_token_waits_for_a_space(self, monkeypatch):
        monkeypatch.setattr(voice_ws, "TTS_SENTENCE_MAX_CHARS", 10)
        long_token = "a" * 100
        assert force_flush(long_token) == (None, long_token)

    def test_flush_never_splits_a_word(self, monkeypatch):
        monkeypatch.setattr(voice_ws, "TTS_SENTENCE_MAX_CHARS", 8)
        sentence, rest = force_flush("shortish continuation words here")
        assert sentence.endswith("shortish")  # cut at the space, not mid-word
        assert rest == "continuation words here"
