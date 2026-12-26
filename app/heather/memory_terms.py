"""Стемминг опорных слов карты через системный Snowball."""

import ctypes
import re

RUSSIAN = re.compile(r"[а-я]+")


def russian_stems(words: set[str]) -> dict[str, str]:
    russian = {word for word in words if RUSSIAN.fullmatch(word)}
    stems = {word: word for word in words}
    if not russian:
        return stems
    try:
        library = ctypes.CDLL("libstemmer.so.0")
    except OSError:
        return stems
    library.sb_stemmer_new.argtypes = (ctypes.c_char_p, ctypes.c_char_p)
    library.sb_stemmer_new.restype = ctypes.c_void_p
    library.sb_stemmer_stem.argtypes = (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int)
    library.sb_stemmer_stem.restype = ctypes.c_char_p
    library.sb_stemmer_delete.argtypes = (ctypes.c_void_p,)
    library.sb_stemmer_delete.restype = None
    stemmer = library.sb_stemmer_new(b"russian", b"UTF_8")
    if not stemmer:
        return stems
    try:
        for word in russian:
            encoded = word.encode()
            normalized = library.sb_stemmer_stem(stemmer, encoded, len(encoded))
            if normalized:
                stems[word] = normalized.decode()
    finally:
        library.sb_stemmer_delete(stemmer)
    return stems
