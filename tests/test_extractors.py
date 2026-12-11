from modscraper.extractors.contacts import decode_cfemail, normalize_phone
from modscraper.page import Page
from modscraper.registry import extractors, load_builtins

load_builtins()

IMPRESSUM = """<html lang="de"><head><title>Impressum</title>
<meta name="author" content="Eva Beispiel">
<meta property="og:image" content="/og.jpg">
<script type="application/ld+json">
{"@type": "Organization", "founder": {"@type": "Person", "name": "Karl Gruber", "jobTitle": "CEO"}}
</script></head><body>
<img src="/logo.png" alt="Logo" width="40"><img data-src="img/a.jpg" srcset="b.jpg 1x, c.jpg 2x">
<p>Geschäftsführer: Mag. Anna Muster, Max Mustermann</p>
<p>Inhaber:</p><p>Dr. Peter Huber MBA</p>
<p>Firmenbuch: FN 12345a Handelsgericht Wien</p>
<p>Tel.: +43 (0) 1 234 56 78</p><p>Fax: +43 1 234 56 79</p><p>Mobil 0664 123 45 67</p>
<p>office [at] muster-gmbh [dot] at</p>
<a href="mailto:Info@Muster-GmbH.at?subject=Hallo">Mail</a> logo@2x.png
<span class="__cf_email__" data-cfemail="CFEMAIL">[email protected]</span>
<a href="tel:+4312345678">Anrufen</a>
<a href="https://other.com/x">extern</a><a href="/kontakt#top">Kontakt</a>
</body></html>"""


def _cf(email: str, key: int = 0x42) -> str:
    return (bytes([key]) + bytes(b ^ key for b in email.encode())).hex()


def page() -> Page:
    return Page(url="https://www.muster-gmbh.at/impressum", html=IMPRESSUM.replace("CFEMAIL", _cf("hidden@muster.at")))


def run(name: str, options: dict | None = None) -> list[dict]:
    return list(extractors.get(name).from_options(options or {}).extract(page()))


def test_emails():
    found = {r["email"]: r["source"] for r in run("emails")}
    assert found == {
        "info@muster-gmbh.at": "mailto",
        "hidden@muster.at": "cloudflare",
        "office@muster-gmbh.at": "text",
    }


def test_emails_same_domain_only():
    found = {r["email"] for r in run("emails", {"same_domain_only": True})}
    assert found == {"info@muster-gmbh.at", "office@muster-gmbh.at"}


def test_cfemail_roundtrip():
    assert decode_cfemail(_cf("a@b.at", 0x13)) == "a@b.at"
    assert decode_cfemail("zz") is None


def test_phones_skip_fax_and_dedupe():
    phones = {r["phone"] for r in run("phones")}
    assert phones == {"+4312345678", "06641234567"}
    with_fax = {r["phone"] for r in run("phones", {"include_fax": True})}
    assert "+4312345679" in with_fax


def test_normalize_phone():
    assert normalize_phone("+43 (0) 664 / 123 45-67") == "+436641234567"
    assert normalize_phone("0043 1 234567") == "+431234567"
    assert normalize_phone("123") is None


def test_names():
    names = {r["name"]: r["role"] for r in run("names")}
    assert names["Karl Gruber"] == "CEO"
    assert names["Eva Beispiel"] == "author"
    assert names["Mag. Anna Muster"] == "Geschäftsführer"
    assert names["Max Mustermann"] == "Geschäftsführer"
    assert names["Dr. Peter Huber"] == "Inhaber"
    assert not any("Wien" in n or "Handelsgericht" in n for n in names)


def test_images():
    srcs = [r["src"] for r in run("images")]
    assert "https://www.muster-gmbh.at/logo.png" in srcs
    assert "https://www.muster-gmbh.at/img/a.jpg" in srcs
    assert "https://www.muster-gmbh.at/c.jpg" in srcs
    assert "https://www.muster-gmbh.at/og.jpg" in srcs
    big = [r["src"] for r in run("images", {"min_size": 100})]
    assert "https://www.muster-gmbh.at/logo.png" not in big


def test_links():
    links = {r["href"]: r["internal"] for r in run("links")}
    assert links["https://other.com/x"] is False
    assert links["https://www.muster-gmbh.at/kontakt"] is True
    ext = run("links", {"external_only": True})
    assert [r["href"] for r in ext] == ["https://other.com/x"]


def test_meta():
    (m,) = run("meta")
    assert m["title"] == "Impressum" and m["lang"] == "de"
    assert m["jsonld_types"] == ["Organization"]


def test_css_items():
    html = """<div class=p><h2>Stuhl</h2><span class=price>49 €</span><a href=/s1>x</a></div>
              <div class=p><h2>Tisch</h2><span class=price>199 €</span><a href=/t1>x</a></div>"""
    p = Page(url="https://shop.at/k", html=html)
    ex = extractors.get("css").from_options({
        "item_selector": ".p",
        "fields": {"title": "h2", "price": ".price", "link": {"selector": "a", "attr": "href"}},
    })
    assert list(ex.extract(p)) == [
        {"title": "Stuhl", "price": "49 €", "link": "https://shop.at/s1"},
        {"title": "Tisch", "price": "199 €", "link": "https://shop.at/t1"},
    ]
