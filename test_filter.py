"""Offline check of the keyword filter against the seed dictionary (no Supabase needed)."""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(__file__))
import moderate  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SEED = os.path.join(HERE, "seed_words.sql")
if not os.path.exists(SEED):
    SEED = os.path.join(HERE, "..", "seed_words.sql")


def load_seed():
    text = open(SEED, encoding="utf-8").read()
    banned_block, allowed_block = text.split("insert into public.allowed_words")
    banned = re.findall(r"\('([^']+)',\s*'(any|start|exact)',\s*'([^']+)'\)", banned_block)
    allowed = re.findall(r"\('([^']+)'\)", allowed_block)
    return banned, allowed


class OfflineFilter(moderate.WordFilter):
    def __init__(self, banned, allowed):
        self.banned = [(moderate.normalize(w), m, r) for w, m, r in banned]
        self.allowed = [moderate.normalize(w) for w in allowed]


def main():
    f = OfflineFilter(*load_seed())
    clean = ["привет", "мандарин", "застрахуй", "сукно", "небо", "потребление", "хлеб",
             "херсон", "майнкрафт", "ебург", "суккулент", "употреблять", "блок", "мод"]
    dirty = ["бля", "бляяять", "х*й", "xyй", "пиздец", "сука", "ёбаный", "заебал",
             "fuck", "долбоёб", "охуенно", "нахуй", "пидор", "жопа"]
    bad = 0
    for w in clean:
        r = f.reason(w)
        if r:
            bad += 1
            print("FALSE POSITIVE:", w, "->", r)
    for w in dirty:
        if not f.reason(w):
            bad += 1
            print("MISSED:", w)
    print("problems:", bad)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
