"""`X-Treg-Route-Complete`: when two providers' answers about another subject than the one asked
confirm each other.

An answer whose identifier differs from the one the caller sent waits for a second provider. The two
confirm each other only when nothing they both report contradicts, and each one's departure from the
question is an identifier the other reports with the same value. A shared host, a shared group page
or the name the caller sent never stands in for the new identity, and the spelling of a URL or a
name never vetoes it."""

from __future__ import annotations

import copy

import pytest

from treg.application.call import service as call_service
from treg.config import get_settings
from treg.domain.catalog.routing.paths import host

from test_marketplace_call import platform_on  # noqa: F401
from test_routing import _example, _relay_by_provider

COMPANY = "/call/treg.companies.enrich"
PERSON = "/call/treg.people.enrich"
FACEBOOK = "/call/treg.facebook.user.profile"
ACME_LI = "https://www.linkedin.com/company/acme"
_IDS = ("name", "domain", "website", "linkedin_url")


def _prospeo(c: dict) -> dict:
    doc = copy.deepcopy(_example("prospeo.companies.enrich"))
    doc["company"].update({k: c.get(k) for k in _IDS})
    return doc


def _companyenrich(c: dict) -> dict:
    doc = copy.deepcopy(_example("companyenrich.companies.enrich"))
    doc.update({k: c.get(k) for k in ("name", "domain", "website")})
    doc["socials"] = {**doc["socials"], "linkedinUrl": c.get("linkedin_url")}
    return doc


def _leadmagic(c: dict) -> dict:
    doc = copy.deepcopy(_example("leadmagic.companies.enrich"))
    doc.update(companyName=c.get("name"), websiteUrl=c.get("website"), linkedin_url=c.get("linkedin_url"))
    return doc


def _pdl(c: dict) -> dict:
    doc = copy.deepcopy(_example("pdl.companies.enrich"))
    doc.update(display_name=c.get("name"), website=c.get("website"), linkedin_url=c.get("linkedin_url"))
    return doc


def _apollo(p: dict) -> dict:
    doc = copy.deepcopy(_example("apollo.people.enrich"))
    doc["person"].update(name=p["full_name"], first_name=p["first_name"], last_name=p["last_name"],
                         linkedin_url=p["linkedin_url"])
    if p.get("company_domain"):
        doc["person"]["organization"]["primary_domain"] = p["company_domain"]
    return doc


def _icypeas(p: dict) -> dict:
    doc = copy.deepcopy(_example("icypeas.people.enrich"))
    doc["result"].update(firstname=p["first_name"], lastname=p["last_name"], url=p["linkedin_url"])
    return doc


def _ocean(p: dict) -> dict:
    doc = copy.deepcopy(_example("oceanio.people.enrich"))
    doc.update(name=p["full_name"], firstName=p["first_name"], lastName=p["last_name"], linkedinUrl=p["linkedin_url"])
    if p.get("company_domain"):
        doc["domain"] = p["company_domain"]
    return doc


def _scrapecreators(f: dict) -> dict:
    return {**_example("scrapecreators.x.v1-facebook-profile"), **f}


# provider (its env name), the relay's host key, how its body is built
PROVIDERS = {
    "prospeo": ("prospeo", _prospeo),
    "companyenrich": ("companyenrich", _companyenrich),
    "leadmagic": ("leadmagic", _leadmagic),
    "pdl": ("peopledatalabs", _pdl),
    "apollo": ("apollo", _apollo),
    "icypeas": ("icypeas", _icypeas),
    "oceanio": ("ocean.io", _ocean),
    "scrapecreators": ("scrapecreators", _scrapecreators),
}


def _co(name, domain=None, website=None, linkedin_url=None) -> dict:
    return {"name": name, "domain": domain, "website": website, "linkedin_url": linkedin_url}


def _person(full_name, first_name, last_name, linkedin_url="https://www.linkedin.com/in/patrickcollison",
            company_domain=None) -> dict:
    return {"full_name": full_name, "first_name": first_name, "last_name": last_name, "linkedin_url": linkedin_url,
            "company_domain": company_domain}


STRIPE_JOBS = _co("Stripe", "stripe.com", "https://stripe.com/jobs", "https://www.linkedin.com/company/stripe")

# (case, path, ask, {provider: answer}, expected status, expected output field and value on a 200)
CASES = [
    ("01 a page on the host matches the homepage", COMPANY, {"website": "https://stripe.com/about"},
     {"crawl4ai": None}, 200, None),
    ("02 another tenant of a shared host, one provider", COMPANY, {"website": "https://sites.google.com/view/acme"},
     {"companyenrich": _co("Beta LLC", "sites.google.com", "https://sites.google.com/view/beta")}, 502, None),
    ("03 two tenants of a shared host", COMPANY, {"website": "https://acme.example"},
     {"prospeo": _co("Gamma LLC", None, "https://sites.google.com/view/gamma"),
      "companyenrich": _co("Beta LLC", None, "https://sites.google.com/view/beta")}, 502, None),
    ("04 two tenants with their own LinkedIn pages", COMPANY, {"domain": "acme.example", "linkedin_url": ACME_LI},
     {"prospeo": _co("Gamma LLC", None, "https://sites.google.com/view/gamma", "https://www.linkedin.com/company/gamma"),
      "companyenrich": _co("Beta LLC", None, "https://sites.google.com/view/beta",
                           "https://www.linkedin.com/company/beta")}, 502, None),
    ("05 one directory host told apart by the query", COMPANY, {"website": "https://acme.example"},
     {"prospeo": _co("Gamma LLC", None, "https://directory.example?company=gamma"),
      "companyenrich": _co("Beta LLC", None, "https://directory.example?company=beta")}, 502, None),
    ("06 two domains behind one group page", COMPANY, {"website": "https://acme.example"},
     {"prospeo": _co("Gamma LLC", "gamma.example", "https://group.example/our-brands"),
      "companyenrich": _co("Beta LLC", "beta.example", "https://group.example/our-brands")}, 502, None),
    ("07 a renamed company: homepage and a page on it", COMPANY, {"website": "https://old.example"},
     {"prospeo": _co("Newco", "new.example", "https://new.example"),
      "companyenrich": _co("Newco", "new.example", "https://new.example/about")}, 200, ("name", "Newco")),
    ("08 a name lookup: two companies behind one group page", COMPANY, {"name": "Acme LLC"},
     {"prospeo": _co("Gamma LLC", None, "https://group.example/brands"),
      "companyenrich": _co("Beta LLC", None, "https://group.example/brands")}, 502, None),
    ("09 a name lookup both answer with one other name", COMPANY, {"name": "Acme LLC"},
     {"prospeo": _co("Newco"), "companyenrich": _co("Newco")}, 200, ("name", "Newco")),
    ("10 a renamed profile with a middle initial", PERSON,
     {"linkedin_url": "https://www.linkedin.com/in/old-handle"},
     {"apollo": _person("Patrick J. Collison", "Patrick", "Collison"),
      "icypeas": _person(None, "Patrick", "Collison")}, 200, ("last_name", "Collison")),
    ("10b a renamed profile with an extra space", PERSON,
     {"linkedin_url": "https://www.linkedin.com/in/old-handle"},
     {"apollo": _person("Patrick  Collison", "Patrick", "Collison"),
      "icypeas": _person(None, "Patrick", "Collison")}, 200, ("last_name", "Collison")),
    ("11 a default port", COMPANY, {"website": "https://old.example"},
     {"prospeo": {**STRIPE_JOBS, "website": "https://stripe.com:443/jobs"},
      "companyenrich": STRIPE_JOBS}, 200, ("name", "Stripe")),
    ("12 an escaped letter", COMPANY, {"website": "https://old.example"},
     {"prospeo": {**STRIPE_JOBS, "website": "https://stripe.com/%6Aobs"},
      "companyenrich": STRIPE_JOBS}, 200, ("name", "Stripe")),
    ("13 a LinkedIn school page with a fragment", COMPANY, {"website": "https://old.example"},
     {"prospeo": {**STRIPE_JOBS, "linkedin_url": "https://www.linkedin.com/school/stripe#about"},
      "companyenrich": {**STRIPE_JOBS, "linkedin_url": "https://www.linkedin.com/school/stripe"}}, 200, ("name", "Stripe")),
    ("14 one provider names another host for a domain", COMPANY, {"domain": "acme.example"},
     {"leadmagic": _co("Other Co", None, "https://other.example/about")}, 502, None),
    ("14b the same through PDL", COMPANY, {"domain": "acme.example"},
     {"pdl": _co("Other Co", None, "https://other.example/about")}, 502, None),
    ("15 one group homepage, two LinkedIn pages", COMPANY, {"domain": "acme.example", "linkedin_url": ACME_LI},
     {"prospeo": _co("Gamma LLC", None, "https://group.example/", "https://www.linkedin.com/company/gamma"),
      "companyenrich": _co("Beta LLC", None, "https://group.example/", "https://www.linkedin.com/company/beta")}, 502, None),
    ("16 a store number is part of the name", COMPANY, {"name": "Acme Store #101"},
     {"prospeo": _co("Acme Store #102")}, 502, None),
    ("17 fragment routes are tenants", COMPANY, {"website": "https://acme.example"},
     {"prospeo": _co("Gamma LLC", None, "https://directory.example/#/company/gamma"),
      "companyenrich": _co("Beta LLC", None, "https://directory.example/#/company/beta")}, 502, None),
    ("17b fragment routes alone tell the tenants apart", COMPANY, {"website": "https://acme.example"},
     {"prospeo": _co("Acme", None, "https://directory.example/#/company/gamma"),
      "companyenrich": _co("Acme", None, "https://directory.example/#/company/beta")}, 502, None),
    ("18 the asked name repeated, two different new identities", COMPANY,
     {"name": "Acme", "domain": "acme.example", "linkedin_url": ACME_LI},
     {"prospeo": _co("Acme", "other.example"),
      "companyenrich": _co("Acme", None, None, "https://www.linkedin.com/company/other")}, 502, None),
    ("19 a homepage does not settle which brand", COMPANY, {"website": "https://old.example"},
     {"prospeo": _co("Gamma LLC", None, "https://group.example"),
      "companyenrich": _co("Beta LLC", None, "https://group.example/brand/beta")}, 502, None),
    ("20 a full name split two ways", PERSON, {"full_name": "Mary Jane Johnson", "domain": "acme.example"},
     {"apollo": _person("Mary Jane Doe", "Mary Jane", "Doe", "https://www.linkedin.com/in/maryjanedoe"),
      "oceanio": _person("Mary Jane Doe", "Mary", "Jane Doe", "https://www.linkedin.com/in/maryjanedoe")},
     200, ("full_name", "Mary Jane Doe")),
    ("23 another person's full name against a first and last name, one provider", PERSON,
     {"first_name": "Mary", "last_name": "Johnson", "domain": "acme.example"},
     {"apollo": _person("John Smith", None, None, "https://www.linkedin.com/in/johnsmith")}, 502, None),
    ("23b the asked person with a middle name, one provider", PERSON,
     {"first_name": "Mary", "last_name": "Johnson", "domain": "acme.example"},
     {"apollo": _person("Mary Jane Johnson", None, None, "https://www.linkedin.com/in/maryjohnson")},
     200, ("full_name", "Mary Jane Johnson")),
    ("24 a repeated word is part of the name, one provider", COMPANY, {"name": "Johnson & Johnson"},
     {"prospeo": _co("Johnson", "johnson.example", "https://johnson.example")}, 502, None),
    ("25 a homepage on the default port and a page on another port, one provider", COMPANY,
     {"website": "https://directory.example:443"},
     {"prospeo": _co("Other Company", None, "https://directory.example:8443/brand")}, 502, None),
    ("25b a homepage with no port and the homepage on the default port, one provider", COMPANY,
     {"website": "https://directory.example"},
     {"prospeo": _co("Other Company", None, "https://directory.example:443/")}, 200, ("name", "Other Company")),
    ("26 a profile URL with and without www, one provider", FACEBOOK,
     {"url": "https://facebook.com/mantraindianfolsom"},
     {"scrapecreators": {"name": "Mantraindian", "url": "https://www.facebook.com/mantraindianfolsom"}},
     200, ("name", "Mantraindian")),
    ("26b another profile on the same site, one provider", FACEBOOK,
     {"url": "https://facebook.com/someoneelse"},
     {"scrapecreators": {"name": "Mantraindian", "url": "https://www.facebook.com/mantraindianfolsom"}}, 502, None),
    ("27 a hospital and its foundation on one site", COMPANY, {"name": "Old Hospital", "domain": "old.example"},
     {"prospeo": _co("County Hospital", "newhospital.example", "https://newhospital.example"),
      "companyenrich": _co("County Hospital Foundation", "newhospital.example",
                           "https://newhospital.example/foundation")}, 502, None),
    ("27b a store and its branch on one group homepage", COMPANY, {"website": "https://acme.example"},
     {"prospeo": _co("Acme Store #101", None, "https://group.example"),
      "companyenrich": _co("Acme Store", None, "https://group.example")}, 502, None),
    ("28 a company's abbreviation and full name on one site and LinkedIn page", COMPANY,
     {"website": "https://old.example"},
     {"prospeo": _co("IBM", "ibm.com", "https://www.ibm.com", "https://linkedin.com/company/ibm"),
      "companyenrich": _co("International Business Machines Corporation", "ibm.com", "https://www.ibm.com",
                           "https://linkedin.com/company/ibm")}, 200, ("name", "IBM")),
    ("28b an abbreviation and a full name on one site alone", COMPANY, {"website": "https://old.example"},
     {"prospeo": _co("IBM", "ibm.com", "https://www.ibm.com"),
      "companyenrich": _co("International Business Machines Corporation", "ibm.com", "https://www.ibm.com")},
     502, None),
    ("29 a LinkedIn page by its numeric id and by its vanity name", COMPANY, {"website": "https://old.example"},
     {"prospeo": _co("People Data Labs", "peopledatalabs.com", "https://peopledatalabs.com",
                     "https://www.linkedin.com/company/18170482"),
      "companyenrich": _co("People Data Labs", "peopledatalabs.com", "https://peopledatalabs.com",
                           "https://www.linkedin.com/company/peopledatalabs")}, 200, ("name", "People Data Labs")),
    ("29b two LinkedIn numeric ids", COMPANY, {"website": "https://old.example"},
     {"prospeo": _co("People Data Labs", "peopledatalabs.com", "https://peopledatalabs.com",
                     "https://www.linkedin.com/company/18170482"),
      "companyenrich": _co("People Data Labs", "peopledatalabs.com", "https://peopledatalabs.com",
                           "https://www.linkedin.com/company/99999999")}, 502, None),
    ("30 a kana voicing mark is part of the name, one provider", COMPANY, {"name": "株式会社カトー"},
     {"prospeo": _co("株式会社ガトー", "gato.example", "https://gato.example")}, 502, None),
    ("30b a decomposed spelling of the asked kana, one provider", COMPANY, {"name": "株式会社ガトー"},
     {"prospeo": _co("株式会社\u30ab\u3099トー", "gato.example", "https://gato.example")}, 200, ("name", "株式会社\u30ab\u3099トー")),
    ("30c an accent on a Latin letter, one provider", COMPANY, {"name": "Café Lumière"},
     {"prospeo": _co("Cafe Lumiere", "lumiere.example", "https://lumiere.example")}, 200, ("name", "Cafe Lumiere")),
    ("31 a query value told apart by case, one provider", COMPANY, {"website": "https://directory.example?org=%41bC"},
     {"prospeo": _co("Other Company", None, "https://directory.example?org=abc")}, 502, None),
    ("31b a path told apart by case, one provider", COMPANY, {"website": "https://directory.example/Team"},
     {"prospeo": _co("Other Company", None, "https://directory.example/%74eam")}, 502, None),
    ("31c an escaped letter of the same case, one provider", COMPANY, {"website": "https://directory.example/Team"},
     {"prospeo": _co("Acme", None, "https://directory.example/%54eam")}, 200, ("name", "Acme")),
    ("32 the default port written with leading zeros, one provider", COMPANY, {"website": "https://directory.example"},
     {"prospeo": _co("Other Company", None, "https://directory.example:00443")}, 200, ("name", "Other Company")),
    ("32b another port written with leading zeros, one provider", COMPANY, {"website": "https://directory.example"},
     {"prospeo": _co("Other Company", None, "https://directory.example:08443/brand")}, 502, None),
    ("34 a page on the hosting domain asked names a tenant: a miss, one provider", COMPANY, {"domain": "hosting.example"},
     {"prospeo": _co("Example Club", "hosting.example", "https://hosting.example/example-club-1ed8b")},
     200, ("name", None)),
    ("34b a tenant first, then the company asked", COMPANY, {"domain": "hosting.example"},
     {"prospeo": _co("Example Club", "hosting.example", "https://hosting.example/example-club-1ed8b"),
      "companyenrich": _co("Hosting", "hosting.example", "https://hosting.example")}, 200, ("name", "Hosting")),
    ("34c a locale and an index page together are the site itself, one provider", COMPANY, {"domain": "acme.example"},
     {"prospeo": _co("Acme", "acme.example", "https://acme.example/en-us/index.html")}, 200, ("name", "Acme")),
    ("34d an index page is the site itself, one provider", COMPANY, {"domain": "acme.example"},
     {"prospeo": _co("Acme", "acme.example", "https://acme.example/index.html")}, 200, ("name", "Acme")),
    ("34e a locale page is the site itself, one provider", COMPANY, {"domain": "acme.example"},
     {"prospeo": _co("Acme", "acme.example", "https://www.acme.example/en-us/")}, 200, ("name", "Acme")),
    ("34f a name lookup keeps a company hosted on a page, one provider", COMPANY, {"name": "Example Club"},
     {"prospeo": _co("Example Club", "hosting.example", "https://hosting.example/example-club-1ed8b")},
     200, ("name", "Example Club")),
    ("34g a caller who asked for the page keeps its tenant, one provider", COMPANY,
     {"website": "https://hosting.example/example-club-1ed8b"},
     {"prospeo": _co("Example Club", "hosting.example", "https://hosting.example/example-club-1ed8b")},
     200, ("name", "Example Club")),
    ("34h the host's homepage asked: the tenant is skipped for the company", COMPANY,
     {"website": "https://hosting.example/"},
     {"prospeo": _co("Example Club", "hosting.example", "https://hosting.example/example-club-1ed8b"),
      "companyenrich": _co("Hosting", "hosting.example", "https://hosting.example")}, 200, ("name", "Hosting")),
    ("34i a page on the host the caller's LinkedIn page names, one provider", COMPANY,
     {"domain": "acme.example", "linkedin_url": ACME_LI},
     {"prospeo": _co("Acme", "acme.example", "https://acme.example/jobs", ACME_LI)}, 200, ("name", "Acme")),
    ("34j the name and domain asked, a page on that domain as the website, one provider", COMPANY,
     {"name": "Acme", "domain": "acme.example"},
     {"prospeo": _co("Acme", "acme.example", "https://acme.example/jobs")}, 200, ("name", "Acme")),
    ("34k the domain and another name asked, a tenant page, one provider", COMPANY,
     {"name": "Hosting", "domain": "hosting.example"},
     {"prospeo": _co("Example Club", "hosting.example", "https://hosting.example/example-club-1ed8b")},
     200, ("name", None)),
    ("34l a homepage with a tracking parameter: the tenant is skipped for the company", COMPANY,
     {"website": "https://hosting.example/?utm_source=linkedin"},
     {"prospeo": _co("Example Club", "hosting.example", "https://hosting.example/example-club-1ed8b"),
      "companyenrich": _co("Hosting", "hosting.example", "https://hosting.example")}, 200, ("name", "Hosting")),
    ("34m a tenant's own query parameter names the page asked, one provider", COMPANY,
     {"website": "https://hosting.example/?org=example-club"},
     {"prospeo": _co("Example Club", "hosting.example", "https://hosting.example/?org=example-club")},
     200, ("name", "Example Club")),
    ("34n a host asked, a tenant named by a query parameter: skipped for the company", COMPANY,
     {"domain": "hosting.example"},
     {"prospeo": _co("Example Club", "hosting.example", "https://hosting.example/?org=example-club"),
      "companyenrich": _co("Hosting", "hosting.example", "https://hosting.example")}, 200, ("name", "Hosting")),
    ("33 a full name without the asked last name, one provider", PERSON,
     {"first_name": "Mary", "last_name": "Johnson", "domain": "acme.example"},
     {"apollo": _person("Mary", None, None, "https://www.linkedin.com/in/marysomeone")}, 502, None),
    ("33b a full name without the asked last name after a two-word first name, one provider", PERSON,
     {"first_name": "Mary Jane", "last_name": "Johnson", "domain": "acme.example"},
     {"apollo": _person("Mary Jane", None, None, "https://www.linkedin.com/in/marysomeone")}, 502, None),
    ("34 a numeric LinkedIn page for an asked vanity handle, one provider", COMPANY,
     {"linkedin_handle": "people-data-labs"},
     {"prospeo": _co("Other Company", None, None, "https://www.linkedin.com/company/99999999")}, 502, None),
    ("34b a numeric LinkedIn profile for an asked vanity handle, one provider", PERSON,
     {"linkedin_handle": "expected-person"},
     {"apollo": _person("Different Person", "Different", "Person", "https://www.linkedin.com/in/99999999")}, 502, None),
    ("34c a numeric LinkedIn page for an asked vanity URL, one provider", COMPANY,
     {"linkedin_url": "https://www.linkedin.com/company/peopledatalabs"},
     {"prospeo": _co("Other Company", None, None, "https://www.linkedin.com/company/99999999")}, 502, None),
    ("35 two other people who share a first name", PERSON, {"full_name": "Mary Jones", "domain": "example.org"},
     {"apollo": _person("John Smith", "John", "Smith", None),
      "oceanio": _person("John Evans", "John", "Evans", None)}, 502, None),
    ("35b two other people who share a last name", PERSON, {"full_name": "Mary Jones", "domain": "example.org"},
     {"apollo": _person("John Smith", "John", "Smith", None),
      "oceanio": _person("Alice Smith", "Alice", "Smith", None)}, 502, None),
    ("35c two answers with one other full name", PERSON, {"full_name": "Mary Jones", "domain": "example.org"},
     {"apollo": _person("John Smith", "John", "Smith", None),
      "oceanio": _person("John Smith", "John", "Smith", None)}, 200, ("full_name", "John Smith")),
    ("38 a Devanagari vowel sign is part of a person's name, one provider", PERSON,
     {"full_name": "कमल शर्मा", "domain": "acme.example"},
     {"apollo": _person("कमला शर्मा", "कमला", "शर्मा", "https://www.linkedin.com/in/kamala")}, 502, None),
    ("38b a Devanagari vowel sign is part of a company's name, one provider", COMPANY, {"name": "कमल प्रकाशन"},
     {"prospeo": _co("कमला प्रकाशन", "kamala.example", "https://kamala.example")}, 502, None),
    ("38c a Bengali vowel sign is part of a person's name, one provider", PERSON,
     {"full_name": "দীপ সেন", "domain": "acme.example"},
     {"apollo": _person("দীপা সেন", "দীপা", "সেন", "https://www.linkedin.com/in/dipa")}, 502, None),
    ("38d the asked Devanagari name, one provider", COMPANY, {"name": "कमल प्रकाशन"},
     {"prospeo": _co("कमल  प्रकाशन", "kamal.example", "https://kamal.example")}, 200, ("name", "कमल  प्रकाशन")),
    ("36c two answers split the asked two-word first name another way", PERSON,
     {"first_name": "Mary Jane", "last_name": "Johnson", "domain": "acme.example"},
     {"apollo": _person("Mary Jane Johnson", "Mary", "Jane Johnson", "https://www.linkedin.com/in/maryjanejohnson"),
      "oceanio": _person("Mary Jane Johnson", "Mary", "Jane Johnson", "https://www.linkedin.com/in/maryjanejohnson")},
     200, ("full_name", "Mary Jane Johnson")),
    ("36d two answers split the middle name two ways", PERSON,
     {"first_name": "Mary", "last_name": "Johnson", "domain": "acme.example"},
     {"apollo": _person("Mary Jane Johnson", "Mary Jane", "Johnson", "https://www.linkedin.com/in/maryjanejohnson"),
      "oceanio": _person("Mary Jane Johnson", "Mary", "Jane Johnson", "https://www.linkedin.com/in/maryjanejohnson")},
     200, ("full_name", "Mary Jane Johnson")),
    ("36e the same two splits the other way round", PERSON,
     {"first_name": "Mary", "last_name": "Johnson", "domain": "acme.example"},
     {"apollo": _person("Mary Jane Johnson", "Mary", "Jane Johnson", "https://www.linkedin.com/in/maryjanejohnson"),
      "oceanio": _person("Mary Jane Johnson", "Mary Jane", "Johnson", "https://www.linkedin.com/in/maryjanejohnson")},
     200, ("full_name", "Mary Jane Johnson")),
    ("39 one full name and LinkedIn page, the middle name split two ways", PERSON,
     {"first_name": "Jordan", "last_name": "Lee", "domain": "acme.example"},
     {"apollo": _person("Jordan Morgan Lee", "Jordan Morgan", "Lee", "https://www.linkedin.com/in/jordanmorganlee", "acme.example"),
      "oceanio": _person("Jordan Morgan Lee", "Jordan", "Morgan Lee", "https://www.linkedin.com/in/jordanmorganlee", "acme.example")},
     200, ("full_name", "Jordan Morgan Lee")),
    ("39b the same name reordered at another employer, no LinkedIn", PERSON,
     {"first_name": "Jordan", "last_name": "Lee", "domain": "acme.example"},
     {"apollo": _person("Lee Morgan Jordan", "Lee Morgan", "Jordan", None, "other.example"),
      "oceanio": _person("Jordan Morgan Lee", "Jordan", "Morgan Lee", None, "acme.example")}, 502, None),
    ("39c the reordered name answered second, no LinkedIn", PERSON,
     {"first_name": "Jordan", "last_name": "Lee", "domain": "acme.example"},
     {"apollo": _person("Jordan Morgan Lee", "Jordan", "Morgan Lee", None, "acme.example"),
      "oceanio": _person("Lee Morgan Jordan", "Lee Morgan", "Jordan", None, "other.example")}, 502, None),
    ("39d the reordered name at another employer, two LinkedIn pages", PERSON,
     {"first_name": "Jordan", "last_name": "Lee", "domain": "acme.example"},
     {"apollo": _person("Lee Morgan Jordan", "Lee Morgan", "Jordan", "https://www.linkedin.com/in/leemorganjordan",
                        "other.example"),
      "oceanio": _person("Jordan Morgan Lee", "Jordan", "Morgan Lee", "https://www.linkedin.com/in/jordanmorganlee", "acme.example")}, 502, None),
    ("39e a reordered full name for an asked first and last name, one provider", PERSON,
     {"first_name": "Jordan", "last_name": "Lee", "domain": "acme.example"},
     {"apollo": _person("Lee Morgan Jordan", None, None, None, "other.example")}, 502, None),
    ("40 an extra word before the asked first name, one provider", PERSON,
     {"first_name": "Jordan", "last_name": "Lee", "domain": "acme.example"},
     {"apollo": _person("Morgan Jordan Lee", None, None, None, "other.example")}, 502, None),
    ("40b an extra word after the asked last name, one provider", PERSON,
     {"first_name": "Jordan", "last_name": "Lee", "domain": "acme.example"},
     {"apollo": _person("Jordan Lee Morgan", None, None, None, "other.example")}, 502, None),
    ("40c a word inside the asked last name, one provider", PERSON,
     {"first_name": "Jordan", "last_name": "van Meer", "domain": "north.example"},
     {"apollo": _person("Jordan van der Meer", None, None, None, "north.example")}, 502, None),
    ("40d a middle name between the asked first and last name, one provider", PERSON,
     {"first_name": "Jordan", "last_name": "Lee", "domain": "acme.example"},
     {"apollo": _person("Jordan Morgan Lee", None, None, None, "acme.example")}, 200, ("full_name", "Jordan Morgan Lee")),
    ("41 a one-word name sent as the last name only, one provider", PERSON,
     {"linkedin_url": "https://www.linkedin.com/in/sukarno", "last_name": "Sukarno"},
     {"apollo": _person("Sukarno", None, None, "https://www.linkedin.com/in/sukarno")}, 200, ("full_name", "Sukarno")),
    ("41b the same one-word name sent as the first name only, one provider", PERSON,
     {"linkedin_url": "https://www.linkedin.com/in/sukarno", "first_name": "Sukarno"},
     {"apollo": _person("Sukarno", None, None, "https://www.linkedin.com/in/sukarno")}, 200, ("full_name", "Sukarno")),
    ("42 half of a compound first name sent alone, one provider", PERSON,
     {"email": "jean-luc.martin@acme.example", "first_name": "Jean-Luc"},
     {"apollo": _person("Jean", None, None, None)}, 502, None),
    ("42b the other half of a compound first name, one provider", PERSON,
     {"email": "jean-luc.martin@acme.example", "first_name": "Jean-Luc"},
     {"apollo": _person("Luc", None, None, None)}, 502, None),
    ("42c a compound first name reversed, one provider", PERSON,
     {"email": "jean-luc.martin@acme.example", "first_name": "Jean-Luc"},
     {"apollo": _person("Luc Jean", None, None, None)}, 502, None),
    ("42d the compound first name exactly, one provider", PERSON,
     {"email": "jean-luc.martin@acme.example", "first_name": "Jean-Luc"},
     {"apollo": _person("Jean-Luc", None, None, None)}, 200, ("full_name", "Jean-Luc")),
    ("42e the compound first name and a surname, one provider", PERSON,
     {"email": "jean-luc.martin@acme.example", "first_name": "Jean-Luc"},
     {"apollo": _person("Jean-Luc Martin", None, None, None)}, 200, ("full_name", "Jean-Luc Martin")),
    ("43 a blank first name beside a LinkedIn URL, one provider", PERSON,
     {"linkedin_url": "https://www.linkedin.com/in/sukarno", "first_name": "   "},
     {"apollo": _person("Sukarno", None, None, "https://www.linkedin.com/in/sukarno")}, 200, ("full_name", "Sukarno")),
    ("43b a blank last name beside a LinkedIn URL, one provider", PERSON,
     {"linkedin_url": "https://www.linkedin.com/in/sukarno", "last_name": " "},
     {"apollo": _person("Sukarno", None, None, "https://www.linkedin.com/in/sukarno")}, 200, ("full_name", "Sukarno")),
    ("37 a profile URL in another case, one provider", FACEBOOK, {"url": "https://facebook.com/MantraIndianFolsom"},
     {"scrapecreators": {"name": "Mantraindian", "url": "https://www.facebook.com/mantraindianfolsom"}},
     200, ("name", "Mantraindian")),
    ("37b another profile in another case, one provider", FACEBOOK, {"url": "https://facebook.com/MantraIndianFolsom2"},
     {"scrapecreators": {"name": "Mantraindian", "url": "https://www.facebook.com/mantraindianfolsom"}}, 502, None),
    ("36 two answers add one middle name to the first name", PERSON,
     {"first_name": "Mary", "last_name": "Johnson", "domain": "acme.example"},
     {"apollo": _person("Mary Jane Johnson", "Mary Jane", "Johnson", "https://www.linkedin.com/in/maryjanejohnson"),
      "oceanio": _person("Mary Jane Johnson", "Mary Jane", "Johnson", "https://www.linkedin.com/in/maryjanejohnson")},
     200, ("full_name", "Mary Jane Johnson")),
    ("36b two answers add one middle name to the last name", PERSON,
     {"first_name": "Mary", "last_name": "Johnson", "domain": "acme.example"},
     {"apollo": _person("Mary Jane Johnson", "Mary", "Jane Johnson", "https://www.linkedin.com/in/maryjanejohnson"),
      "oceanio": _person("Mary Jane Johnson", "Mary", "Jane Johnson", "https://www.linkedin.com/in/maryjanejohnson")},
     200, ("full_name", "Mary Jane Johnson")),
    ("21 a port that is not the scheme's default", COMPANY, {"website": "https://acme.example"},
     {"prospeo": _co("Gamma LLC", None, "https://directory.example:443/brand"),
      "companyenrich": _co("Beta LLC", None, "https://directory.example:80/brand")}, 502, None),
    ("21b the same port spelled two ways, one other brand", COMPANY, {"website": "https://acme.example"},
     {"prospeo": _co("Acme", None, "https://directory.example:443/brand"),
      "companyenrich": _co("Acme", None, "https://directory.example:80/brand")}, 502, None),
    ("22 escapes and ports in every link", COMPANY, {"website": "https://old.example"},
     {"prospeo": {**STRIPE_JOBS, "website": "https://stripe.com/Jobs",
                  "linkedin_url": "https://www.linkedin.com:443/company/stripe"},
      "companyenrich": {**STRIPE_JOBS, "website": "https://stripe.com/%4Aobs",
                        "linkedin_url": "https://www.linkedin.com/company/str%69pe"}}, 200, ("name", "Stripe")),
]


def _derived(answer: dict | None) -> dict | None:
    """The answer as an adapter that fills a missing domain from the website reports it."""
    if not answer or "domain" not in answer or answer["domain"] or not answer.get("website"):
        return answer
    return {**answer, "domain": host(answer["website"])}


@pytest.mark.parametrize("derive", [False, True], ids=["as-sent", "domain-from-website"])
@pytest.mark.parametrize("path, ask, answers, status, field", [c[1:] for c in CASES], ids=[c[0] for c in CASES])
async def test_two_providers_confirm_another_subject_only_when_they_name_the_same_one(
        clients, platform_on, monkeypatch, path, ask, answers, status, field, derive):
    """Each case holds whether a provider's adapter reports a missing domain or fills it from the
    website: a domain derived from a shared host names the host, not the company."""
    if derive:
        answers = {p: _derived(a) for p, a in answers.items()}
    names = list(answers)
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", ",".join(names))
    for p in names:
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{p.upper()}", "test-key")
    monkeypatch.setenv("TREG_CLIENT_ID_SECRET", "test-secret")
    get_settings.cache_clear()
    script = {}
    for p, answer in answers.items():
        host, build = PROVIDERS.get(p, (p, None))
        body = _example(f"{p}.companies.enrich") if answer is None else build(answer)
        script[host] = [(200, body)] * 3
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(script, seen))
    r = await clients.post(path, json=ask, headers={"X-Treg-Route-Complete": "1", "X-Treg-Route-Prefer": ",".join(names)})
    assert {s[0] for s in seen} == set(script), r.text
    assert r.status_code == status, r.text
    if field is not None:
        assert r.json()["output"][field[0]] == field[1], r.text
    get_settings.cache_clear()


@pytest.mark.parametrize("ask, status, asked", [
    ({"domain": "example.org"}, 502, ["orbisearch", "apollo"]),   # another company: never the thin fallback
    ({"domain": "microsoft.com"}, 200, ["orbisearch"]),          # the company asked: full enough, Apollo not paid
], ids=["another-company", "the-company-asked"])
async def test_a_company_answer_is_checked_for_its_subject_before_its_fullness(
        clients, platform_on, monkeypatch, ask, status, asked):
    """OrbiSearch's answer fills 8 of the 15 fields the bar counts: it ends the route when it is the
    company asked, and is never returned when it names another, however thin."""
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "orbisearch,apollo")
    for p in ("orbisearch", "apollo"):
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{p.upper()}", "test-key")
    monkeypatch.setenv("TREG_CLIENT_ID_SECRET", "test-secret")
    get_settings.cache_clear()
    apollo = copy.deepcopy(_example("apollo.companies.enrich"))
    apollo["organization"].update(name="Other Co", primary_domain="other.example", website_url="https://other.example",
                                  linkedin_url="https://www.linkedin.com/company/other-co")
    script = {"orbisearch": [(200, _example("orbisearch.companies.enrich"))] * 2, "apollo": [(200, apollo)] * 2}
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(script, seen))
    r = await clients.post(COMPANY, json=ask, headers={"X-Treg-Route-Complete": "1",
                                                       "X-Treg-Route-Prefer": "orbisearch,apollo"})
    assert r.status_code == status, r.text
    assert [s[0] for s in seen] == asked, r.text
    if status == 200:
        assert r.json()["output"]["name"] == "Microsoft"
    get_settings.cache_clear()


async def test_after_two_providers_confirm_a_company_the_full_answer_is_returned(clients, platform_on, monkeypatch):
    """Asked for stripe.co, Aviato and Apollo both report stripe.com. Aviato's answer is thin,
    Apollo's is full: the confirmed company is returned with Apollo's answer, and Hunter is not
    asked."""
    providers = ("aviato", "apollo", "hunter")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", ",".join(providers))
    for p in providers:
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{p.upper()}", "test-key")
    monkeypatch.setenv("TREG_CLIENT_ID_SECRET", "test-secret")
    get_settings.cache_clear()
    script = {p: [(200, _example(f"{p}.companies.enrich"))] * 2 for p in providers}
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(script, seen))
    r = await clients.post(COMPANY, json={"domain": "stripe.co"},
                           headers={"X-Treg-Route-Complete": "1", "X-Treg-Route-Prefer": ",".join(providers)})
    assert r.status_code == 200, r.text
    assert [s[0] for s in seen] == ["aviato", "apollo"], r.text
    assert r.json()["_treg"]["served_by"] == "apollo.companies.enrich", r.text
    get_settings.cache_clear()


async def test_a_tenant_answer_is_a_miss_its_provider_still_bills(clients, platform_on, monkeypatch):
    """A tenant page is a miss whose provider bills it, as for any answer the question rules out:
    the caller pays both attempts, and the routed row's cost note says so."""
    names = ["prospeo", "companyenrich"]
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", ",".join(names))
    for p in names:
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{p.upper()}", "test-key")
    monkeypatch.setenv("TREG_CLIENT_ID_SECRET", "test-secret")
    get_settings.cache_clear()
    answers = {"prospeo": _co("Example Club", "hosting.example", "https://hosting.example/example-club-1ed8b"),
               "companyenrich": _co("Hosting", "hosting.example", "https://hosting.example")}
    script = {PROVIDERS[p][0]: [(200, PROVIDERS[p][1](a))] * 2 for p, a in answers.items()}
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(script, seen))
    for headers in ({}, {"X-Treg-Route-Complete": "1"}):
        seen.clear()
        r = await clients.post(COMPANY, json={"domain": "hosting.example"},
                               headers={"X-Treg-Route-Prefer": ",".join(names), **headers})
        assert r.status_code == 200 and r.json()["output"]["name"] == "Hosting", r.text
        tried = r.json()["_treg"]["tried"]
        assert [t["outcome"] for t in tried] == ["miss", "hit"], r.text
        assert tried[0]["charged_micro"] == 24500, r.text
        assert r.json()["_treg"]["charged_micro"] == tried[0]["charged_micro"] + tried[1]["charged_micro"], r.text
    get_settings.cache_clear()
    from treg.domain.catalog import store as catalog_store
    assert "counts as not found but is still charged" in catalog_store.load().by_id["treg.companies.enrich"]["cost"]["note"]
