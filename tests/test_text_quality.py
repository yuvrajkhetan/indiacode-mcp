"""Garbled-text detection, the OCR safeguard, the OCR time budget and warnings."""

import time

import pytest

from indiacode_mcp import client as client_mod
from indiacode_mcp.cache import Cache
from indiacode_mcp.client import IndiaCodeClient, PageCache, _extract_pdf, with_warning
from indiacode_mcp.parsing import POOR_QUALITY, SUSPECT_QUALITY, is_legacy_hindi, ocr_is_better, text_quality

CLEAN = ("Every agreement by which any one is restrained from exercising a lawful profession, trade "
         "or business of any kind, is to that extent void. One who sells the good-will of a business "
         "may agree with the buyer to refrain from carrying on a similar business, within specified "
         "local limits, so long as the buyer carries on a like business therein, provided that such "
         "limits appear to the Court reasonable, regard being had to the nature of the business. ") * 3
# India Code's own text of the Punjab Chief Court Act, 1866.
GARBLED = ("ACT No. IV OF I8BCi. -- PASSED BY TEE GOVERNOR-GENERAT OF INDU IN COUCTNCIL. (Received "
           "tlie ccsse~zt of tlze Goves.~zo~~ Ge7ze~ul on the 16th Pebruu~y 1866.1 .An A c t to c~mencl "
           "the co~t~stitulio~z q f t J 7 w C/hipJ Qo,z1,rt of Jtcil'icui~u~c) i v ~ the P ~ G ~ z ~ c c ~ "
           "and its De23enclencies. WHEREAS it is exlmlient to amcncl tlit., constitutio ") * 3
# Hindi typed in the Kruti Dev font, from a Chhattisgarh notification.
KRUTIDEV = ("x`g ¼iqfyl½ foHkkx ea=ky;] egkunh Hkou] vVy uxj] jk;iqj vVy uxj] fnukad 28 uoacj 2018 "
            "vf/klwpuk Øekad ,Q 2&07@nks&x`g@jkiqls@2013- & NRrhlx<+ iqfyl vf/kfu;e] 2007 ¼dz-13 "
            "lu~ 2007½ dh /kkjk 51 }kjk iznRr 'kfDr;ksa dks iz;ksx esa ykrs gq;s] iqfyl egkfuns'kd] "
            "jkT; ljdkj ds iwoZ vuqeksnu ls] ,rn~}kjk] NRrhlx<+ iqfyl fofu;e esa fuEufyf[kr vkSj ") * 2


def test_quality_separates_clean_from_garbled():
    assert text_quality(CLEAN) > SUSPECT_QUALITY
    assert text_quality(GARBLED) < POOR_QUALITY


def test_hindi_is_not_judged_as_english():
    assert is_legacy_hindi(KRUTIDEV) and text_quality(KRUTIDEV) is None
    bilingual = "सूचना प्रौद्योगिकी मंत्रालय अधिसूचना नई दिल्ली, 26 फरवरी, 2024 " * 10 + CLEAN
    assert text_quality(bilingual) > SUSPECT_QUALITY


def test_gazette_references_are_neutral():
    refs = "G.S.R. 133(E).—In exercise of the powers Delhi-110064 2(11)/2023-CL&DG CG-DL-E-26022024-252374 "
    assert text_quality(refs * 3 + CLEAN) > SUSPECT_QUALITY


def test_ocr_safeguard():
    assert ocr_is_better(GARBLED, CLEAN)
    assert not ocr_is_better(CLEAN, GARBLED)           # never trade good text for worse
    assert not ocr_is_better(CLEAN, CLEAN + " the")    # not clearly better: keep what we had
    assert ocr_is_better("Opium Act " * 5, CLEAN * 3)  # sparse text replaced by fuller OCR


# ------------------------------------------------------------------ PDF pages

@pytest.fixture
def fake_pdf(monkeypatch):
    """Pages: 1 clean, 2 garbled, 3 scanned (blank), 4 garbled where OCR does worse."""
    layer = [CLEAN, GARBLED, "", GARBLED]
    ocr = {1: CLEAN, 2: CLEAN, 3: "x"}
    calls = []

    def fake_ocr(path, i):
        calls.append(i)
        time.sleep(fake_ocr.delay)
        return ocr.get(i, "")

    fake_ocr.delay = 0
    monkeypatch.setattr(client_mod, "_layer_text", lambda path: list(layer))
    monkeypatch.setattr(client_mod, "_ocr_page", fake_ocr)
    return fake_ocr, calls


def test_garbled_and_scanned_pages_are_ocrd(fake_pdf):
    _, calls = fake_pdf
    r = _extract_pdf("x.pdf", ocr=True, max_ocr_pages=10)
    assert sorted(calls) == [1, 2, 3]                  # the clean page is left alone
    assert r["ocr_pages"] == [2, 3]                    # page 4's OCR was worse, so not used
    assert r["poor_pages"] == [4]
    assert "tlie ccsse" not in r["text"].split("[Page 3]")[0]


def test_ocr_off_reads_layer_only(fake_pdf):
    _, calls = fake_pdf
    r = _extract_pdf("x.pdf", ocr=False, max_ocr_pages=10)
    assert calls == [] and r["skipped_ocr_pages"] == [3] and r["poor_pages"] == [2, 4]


def test_time_budget_and_page_cache(fake_pdf, monkeypatch):
    fake_ocr, calls = fake_pdf
    fake_ocr.delay = 0.3
    monkeypatch.setattr(client_mod, "OCR_WORKERS", 1)
    store = {}
    cache = PageCache(store.get, store.__setitem__)
    first = _extract_pdf("x.pdf", ocr=True, max_ocr_pages=10, budget=0.1, page_cache=cache)
    assert first["unfinished_pages"]                   # stopped early
    assert store                                       # but kept what it finished
    done = set(store)
    calls.clear()
    second = _extract_pdf("x.pdf", ocr=True, max_ocr_pages=10, budget=10, page_cache=cache)
    assert not second["unfinished_pages"]
    assert not done & set(calls), "pages OCR'd last time should come from the cache"
    assert second["ocr_pages"] == [2, 3]


# ------------------------------------------------------------------ warnings

def test_warnings():
    assert "garbled" in with_warning({"text": GARBLED, "source": "s", "ocr_pages": []})["warning"]
    assert "old font encoding" in with_warning({"text": KRUTIDEV, "source": "s", "ocr_pages": []})["warning"]
    r = with_warning({"text": CLEAN, "source": "s", "ocr_pages": [], "poor_pages": [4], "unfinished_pages": [7, 8]})
    assert "Page(s) 4" in r["warning"] and "2 page(s) not yet re-read" in r["warning"]
    assert "poor_pages" not in r and "unfinished_pages" not in r
    assert "warning" not in with_warning({"text": CLEAN, "source": "s", "ocr_pages": []})


# ------------------------------------------------------------------ choosing India Code's text or ours

def _client_with(monkeypatch, india_code_text, pdf_result, pdf_bytes=50_000):
    c = IndiaCodeClient(cache=Cache(directory="off"))
    pdf = {"name": "a.pdf", "size_bytes": pdf_bytes, "download_url": "u", "_uuid": "p", "_md5": "m"}
    txt = {"name": "a.pdf.txt", "size_bytes": 1, "download_url": "t", "_uuid": "t", "_md5": "m"}
    monkeypatch.setattr(IndiaCodeClient, "files", staticmethod(lambda item: {"ORIGINAL": [pdf], "TEXT": [txt]}))
    monkeypatch.setattr(client_mod, "ocr_available", lambda: True)
    calls = []

    async def download_text(url):
        return india_code_text

    async def pdf_text(p):
        calls.append(p["name"])
        return pdf_result

    monkeypatch.setattr(c, "_download_text", download_text)
    monkeypatch.setattr(c, "pdf_text", pdf_text)
    return c, calls


@pytest.mark.anyio
async def test_clean_india_code_text_is_used_as_is(monkeypatch):
    c, calls = _client_with(monkeypatch, CLEAN * 3, None)
    r = await c.document_text({})
    assert calls == [] and r["source"].startswith("text extracted by India Code") and "warning" not in r


@pytest.mark.anyio
async def test_garbled_india_code_text_is_replaced_by_better_ocr(monkeypatch):
    c, calls = _client_with(monkeypatch, GARBLED * 3, {"text": CLEAN * 3, "source": "text read from a.pdf", "ocr_pages": [1]})
    r = await c.document_text({})
    assert calls == ["a.pdf"] and r["text"] == CLEAN * 3 and "instead of India Code's own text" in r["source"]


@pytest.mark.anyio
async def test_garbled_text_is_kept_with_a_warning_when_ocr_is_no_better(monkeypatch):
    c, _ = _client_with(monkeypatch, GARBLED * 3, {"text": GARBLED, "source": "text read from a.pdf", "ocr_pages": []})
    r = await c.document_text({})
    assert r["source"].startswith("text extracted by India Code") and "garbled" in r["warning"]


@pytest.mark.anyio
async def test_sparse_text_triggers_a_pdf_read(monkeypatch):
    c, calls = _client_with(monkeypatch, CLEAN * 3, {"text": CLEAN * 30, "source": "text read from a.pdf", "ocr_pages": [1, 2]},
                            pdf_bytes=3_300_000)
    r = await c.document_text({})
    assert calls == ["a.pdf"] and r["text"] == CLEAN * 30


# English OCR of a scanned Hindi amendment notice (Chhattisgarh Excise Act, page 44).
HINDI_OCR_JUNK = ("MP2 & sata See Wen & ane yaa (fara ere fd) WAN &q SG. wa di. har, fear Tal ware walang "
                  "al. mus waygy, Hrear festa fraray wagr, feats fara wae eras far wn a Prafofea afer, fora ox "
                  "aia wl WewITS BH aga wa ge veer, daar hr sere fey wenfera fear ara wd Wess aa sreenqen ") * 2


def test_ocr_of_hindi_pages_is_not_used(monkeypatch):
    from indiacode_mcp.parsing import looks_english
    assert not looks_english(HINDI_OCR_JUNK) and looks_english(GARBLED) and looks_english(CLEAN)
    monkeypatch.setattr(client_mod, "_layer_text", lambda path: [CLEAN, ""])
    monkeypatch.setattr(client_mod, "_ocr_page", lambda path, i: HINDI_OCR_JUNK)
    r = _extract_pdf("x.pdf", ocr=True, max_ocr_pages=10)
    assert r["ocr_pages"] == [] and r["unreadable_pages"] == [2] and "sata See" not in r["text"]
    assert "may be in Hindi" in with_warning({"text": CLEAN, "source": "s", "ocr_pages": [], "unreadable_pages": [2]})["warning"]
