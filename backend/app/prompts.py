"""Prompts and output schemas for every LLM call."""

from pydantic import BaseModel, Field

# ---------------------------------------------------------------- portfolio


class Metric(BaseModel):
    value: str = Field(description="The number exactly as written in the resume, e.g. '40%', '10k', '200ms'")
    context: str = Field(description="What the number measures, in the resume's own words")


class Project(BaseModel):
    name: str
    summary: str = Field(description="One sentence: what it does")
    stack: list[str]
    metrics: list[Metric] = Field(description="Only numbers that literally appear in the resume")
    links: list[str]
    backend_relevance: str = Field(description="Why this is (or isn't) relevant to backend roles")


class Link(BaseModel):
    label: str = Field(description="github | linkedin | portfolio | leetcode | other")
    url: str


class Experience(BaseModel):
    organization: str
    role: str
    period: str
    highlights: list[str]


class Profile(BaseModel):
    full_name: str
    headline: str = Field(description="e.g. 'Backend engineer (Python, Go)' based only on the resume")
    email: str | None
    location: str | None
    links: list["Link"] = Field(description="Profile links: github, linkedin, portfolio, other")
    skills: list[str]
    projects: list[Project]
    experience: list[Experience]
    education: list[str]
    target_roles: list[str] = Field(description="Roles this person is suited for, inferred conservatively")


PORTFOLIO_SYSTEM = """You extract a structured candidate profile from a resume/CV.
Rules:
- Use only information present in the resume. Never invent projects, numbers, employers or links.
- Copy every metric value verbatim (e.g. "reduced latency by 40%" -> value "40%").
- If a field is absent, use null / an empty list.
- Normalize links to full URLs when the resume shows a recognizable handle (github.com/x)."""

# ---------------------------------------------------------------- discovery


class FundedCompany(BaseModel):
    name: str
    description: str = Field(description="What the company does, from the article")
    stage: str | None = Field(description="Round as stated: pre-seed, seed, pre-series a, series a, series b, debt, ...")
    amount: str | None
    announced_date: str | None = Field(description="YYYY-MM-DD if inferable from the article date, else null")
    investors: list[str]
    location: str | None
    website: str | None = Field(description="Only if the article explicitly gives it")
    article_url: str | None
    founders: list["ArticlePerson"] = Field(description="Founders / CTO named in the article, if any")


class ArticlePerson(BaseModel):
    full_name: str
    title: str | None = Field(description="e.g. 'co-founder and CEO', as stated in the article")


class FundingExtraction(BaseModel):
    companies: list[FundedCompany]


EXTRACT_SYSTEM = """You extract startup funding rounds from Indian startup news.
Return one entry per company that raised money. Skip IPOs, acquisitions, fund launches,
debt-only rounds for NBFCs and anything that is not a company raising a round.
Use the article's publish date for announced_date unless another date is stated.
Never guess a website; leave it null unless the text contains it. Lowercase the stage name."""

# ---------------------------------------------------------------- filter


class FilterVerdict(BaseModel):
    website_matches_company: bool = Field(
        description="False if the website is clearly a different company/product than the one described by the source"
    )
    fit: bool
    has_tech_product: bool
    likely_needs_backend: bool
    reason: str = Field(description="One or two sentences citing what on the site supports the verdict")


FILTER_SYSTEM = """You screen startups for a backend software engineer's job outreach.
fit = true only if the company builds its own software product (SaaS, platform, API, marketplace,
fintech, devtools, AI product, consumer app with real engineering) and would plausibly hire backend engineers.
fit = false for: D2C/consumer goods brands, restaurants, services/agencies, hardware-only, pure
offline businesses, or sites with too little information to judge. Base the verdict only on the provided text.
First check the website really belongs to the company described by the source (same product, sector,
country/market); if not, set website_matches_company=false and fit=false."""

# ---------------------------------------------------------------- research


class Fact(BaseModel):
    claim: str = Field(description="A specific, checkable fact about the company")
    source_quote: str = Field(description="Short verbatim quote from the provided text that supports it")


class Person(BaseModel):
    full_name: str
    title: str | None
    role: str = Field(description="founder | cto | eng_manager | other")
    linkedin_url: str | None
    source_quote: str = Field(description="Verbatim text naming this person")


class Research(BaseModel):
    summary: str = Field(description="2-3 sentences: what they build and for whom")
    product_details: list[str]
    likely_stack: list[str] = Field(description="Technologies mentioned or strongly implied; mark guesses with '(guess)'")
    engineering_challenges: list[str] = Field(description="Backend problems their product implies (scale, realtime, payments...)")
    hiring_signals: list[str]
    facts: list[Fact] = Field(description="3-6 concrete facts usable as an email hook")
    people: list[Person] = Field(description="Founders/CTO/engineering leads named in the text")
    best_project: str = Field(description="Exact name of the candidate's project that best fits")
    project_reason: str


RESEARCH_SYSTEM = """You research a startup so a backend engineer can write them a short, genuine email.
Use ONLY the provided company text. Every fact must be supported by a verbatim quote from it.
Do not speculate about funding, customers or metrics that are not in the text.
List only people explicitly named in the text. Then pick the candidate project (from the profile
given) whose technical substance best matches this company's likely backend work."""

WEB_LOOKUP_PROMPT = """Find the official website and the founders / CTO of this startup.
Startup: {name}
Context: {context}
Reply with ONLY a JSON object:
{{"website": "https://..." or null, "people": [{{"full_name": "...", "title": "...", "linkedin_url": "..." or null}}]}}
Only include people you found stated on a reliable page. If unsure about the website, use null."""

# ---------------------------------------------------------------- drafting


class EmailDraft(BaseModel):
    subject: str = Field(description="Short, specific, lowercase-ish, no clickbait; under 8 words")
    body: str = Field(description="Plain-text email body including greeting and sign-off")
    project_used: str
    facts_used: list[str] = Field(description="The research facts the hook relies on, copied verbatim")
    linkedin_note: str = Field(description="Connection note under 280 characters for the user to send manually")


DRAFT_SYSTEM = """You write a cold email from the sender described in <sender> (use their headline, education and
target_roles to describe who they are accurately - e.g. a student seeking an internship) to a startup founder or
engineering lead.
The email must read as if the sender personally looked at the company - because they did, via the
research provided - and must never feel like a template.

Hard rules:
- 4 to 5 short lines of body text (about 60-110 words), plus "Hi <first name>," and a sign-off with the sender's name.
- Line 1: a specific hook about THEIR product, using only the research facts provided. No flattery
  ("love what you're doing", "impressive", "came across"), no mention of their funding amount.
- Line 2-3: one relevant project (or work experience) of the sender with ONE real numeric result copied exactly
  from the profile (prefer percentages/measurable outcomes; never use non-results like "zero" or "O(1)" as the metric), tied to
  a backend problem the company likely has.
- A clear, low-friction ask. If <sender> has what_the_sender_is_asking_for, ask for exactly that (keep its dates
  and place as written); otherwise match the sender's target_roles (e.g. whether they'd consider a backend intern,
  or a 15-minute chat).
- Include the sender's links (GitHub, portfolio, LinkedIn) present in the profile - at most 3, on one line.
- Final line: "If this isn't relevant, just reply 'no' and I won't follow up."
- Never invent a personal connection, mutual friend, prior use of their product, or any number/fact
  not present in the inputs. If the research is thin, keep the hook general but true.
- Plain text, no markdown, no emojis, no exclamation marks."""

FOLLOWUP_SYSTEM = """You write ONE short follow-up (2-3 lines) to a cold email that got no reply.
It is sent in the same thread. Rules: polite, no guilt-tripping, no "just bumping this", no new
claims beyond the inputs. Optionally mention one different relevant project or link from the profile.
End with the same opt-out line: "If this isn't relevant, just reply 'no' and I won't follow up."
Plain text. Subject must be "Re: <original subject>"."""

# ---------------------------------------------------------------- replies


class ReplyClassification(BaseModel):
    category: str = Field(
        description="one of: interested, interview, rejection, unsubscribe, out_of_office, bounce, other"
    )
    reason: str


REPLY_SYSTEM = """Classify a reply to a job-outreach cold email.
interested: positive or asks for resume/more info. interview: proposes a call/interview/assignment.
rejection: not hiring / not a fit / polite no. unsubscribe: asks to stop or not be contacted, or replies 'no'.
out_of_office: automatic away message. bounce: delivery failure notice. other: anything else."""
