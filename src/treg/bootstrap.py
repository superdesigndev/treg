"""FastAPI composition root and deployment-role manifests."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import re
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager, nullcontext
from copy import copy
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI
from fastapi.routing import APIRoute, request_response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import DBAPIError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import RedirectResponse
from starlette.routing import BaseRoute, Mount

from . import adsconv, analytics, archive, audit, call_events
from .application.call import route as routed_call
from .application import arena, call_object_writer, find_index, images, media
from .application.call import idempotency
from .application.old_calls import OldCallsUnavailable
from . import bootstrap_handlers, page_media, policy
from .bootstrap_http import (
    _BodyDecodeMiddleware,
    _DevTitleMiddleware,
    _ClientNoticeMiddleware,
    _AdminPortMiddleware,
    _LegacyHostRedirectMiddleware,
    _SecurityHeadersMiddleware,
)
from .config import TREG_USER_AGENT, get_settings
from .infra import kv, money_timing, org_traffic, process_memory, request_cpu, turnstile
from .infra.upstream import ssrf
from .infra.loop_stall import start_loop_stall_watch, stop_loop_stall_watch
from .infra.money_trace_runner import start_money_trace, stop_money_trace
from .infra.structured_logging import apply_access_log
from .infra.db import (DB_BUSY_ERRORS, DB_BUSY_WRAPPERS, ReportBusy, background_session_maker,
                       announce_process, log_connection_budget, verify_db)
from .infra.catalog_observations import (
    CachedEndpointObservationReader,
    PostgresEndpointObservationReader,
)
from .routers import call as call_routes
from .routers import sponsored_forward
from .routers.signup_cookies import AffiliateClickMiddleware
from .routers import view as view_routes


AppRole = Literal["all", "dataplane", "control"]
RouteKey = tuple[str, tuple[str, ...], str]

_CONTROL_ROUTE_KEYS: frozenset[RouteKey] = frozenset({
    ('/enrich-arena', ('GET',), 'enrich_arena_page'),
    ('/web-arena', ('GET',), 'web_arena_page'),
    ('/web-arena/leaderboard', ('GET',), 'web_arena_old_leaderboard'),
    ('/web-arena/{asset}', ('GET',), 'web_arena_asset'),
    ('/web-arena/api/tasks', ('GET',), 'web_arena_tasks'),
    ('/web-arena/api/leaderboard', ('GET',), 'web_arena_leaderboard'),
    ('/web-arena/api/quotes', ('POST',), 'web_arena_quote'),
    ('/web-arena/api/runs/{run_id}/start', ('POST',), 'web_arena_start'),
    ('/web-arena/api/runs', ('GET',), 'web_arena_history'),
    ('/web-arena/api/runs/{run_id}', ('GET',), 'web_arena_run'),
    ('/web-arena/api/runs/{run_id}/cancel', ('POST',), 'web_arena_cancel'),
    ('/web-arena/api/runs/{run_id}/attempts/{attempt_id}/rating', ('POST',), 'web_arena_rating'),
    ('/enrich-arena/people-search-bench', ('GET',), 'enrich_arena_page'),
    ('/enrich-arena/leaderboard', ('GET',), 'enrich_arena_page'),
    ('/enrich-arena/{asset}', ('GET',), 'enrich_arena_asset'),
    ('/arena/tasks', ('GET',), 'arena_tasks'),
    ('/arena/insights', ('GET',), 'arena_insights_data'),
    ('/arena/plans', ('POST',), 'arena_plan'),
    ('/arena/runs/{run_id}/start', ('POST',), 'arena_start'),
    ('/arena/runs', ('GET',), 'arena_history'),
    ('/arena/runs/{run_id}', ('GET',), 'arena_run'),
    ('/arena/runs/{run_id}/cancel', ('POST',), 'arena_cancel'),
    ('/arena/runs/{run_id}/evaluations', ('POST',), 'arena_evaluate'),
    ('/arena/runs/{run_id}/reveal', ('POST',), 'arena_reveal'),
    ('/arena/runs/{run_id}/attempts/{attempt_id}/report', ('POST',), 'arena_report'),
    ('/arena/runs/{run_id}/attempts/{attempt_id}/rating', ('POST',), 'arena_rate'),
    ('/arena/runs/{run_id}/attempts/{attempt_id}/verification/plan', ('POST',), 'arena_verification_plan'),
    ('/arena/runs/{run_id}/attempts/{attempt_id}/verification/start', ('POST',), 'arena_verification_start'),
    ('/arena/runs/{run_id}/attempts/{attempt_id}/plan', ('POST',), 'arena_manual_plan'),
    ('/arena/runs/{run_id}/attempts/{attempt_id}/start', ('POST',), 'arena_manual_start'),
    ('/meta', ('GET',), 'meta'),
    ('/providers.json', ('GET',), 'providers_catalog'),
    ('/catalog/pricing', ('GET',), 'catalog_pricing'),
    ('/catalog/platforms', ('GET',), 'catalog_platforms'),
    ('/catalog/platforms/{slug}', ('GET',), 'catalog_platform'),
    ('/catalog/search', ('GET',), 'catalog_search'),
    ('/catalog/daily-free', ('GET',), 'catalog_daily_free'),
    ('/catalog/skills', ('GET',), 'catalog_skills'),
    ('/catalog/find', ('GET',), 'catalog_find'),
    ('/catalog/providers/{service}', ('GET',), 'catalog_provider'),
    ('/catalog/endpoints/{endpoint_id}', ('GET',), 'catalog_endpoint'),
    ('/table-columns/{tool_id:path}', ('GET',), 'table_columns'),
    ('/table-account', ('GET',), 'table_account'),
    ('/catalog/examples/{endpoint_id}', ('GET',), 'catalog_example'),
    ('/catalog', ('GET',), 'catalog_index'),
    ('/catalog/{slug}', ('GET',), 'catalog_page'),
    ('/catalog/{slug:shelf}/{key}', ('GET',), 'catalog_comparison_page'),
    ('/search', ('GET',), 'search_page'),
    ('/agents', ('GET',), 'agents_hub'),
    ('/agents/{agent}', ('GET',), 'agent_page'),
    ('/agents/{agent}.md', ('GET',), 'agent_page'),
    ('/use-cases/{category}/{job}', ('GET',), 'use_case_job_page_nested'),
    ('/use-cases/{category}/{job}.md', ('GET',), 'use_case_job_page_nested'),
    ('/use-cases/{job}', ('GET',), 'use_case_job_page'),
    ('/use-cases/{job}.md', ('GET',), 'use_case_job_page'),
    ('/use-cases', ('GET',), 'use_cases_hub'),
    ('/workflows/{slug}.csv', ('GET',), 'workflow_csv'),
    ('/workflows/{slug}', ('GET',), 'workflow_page'),
    ('/workflows/{slug}.md', ('GET',), 'workflow_page'),
    ('/workflows', ('GET',), 'workflows_hub'),
    ('/catalog.css', ('GET',), 'catalog_css'),
    ('/tools/{service}', ('GET',), 'tools_provider'),
    ('/pricing', ('GET',), 'pricing_page'),
    ('/sitetrack.js', ('GET',), 'sitetrack_js'),
    ('/visit', ('GET',), 'visit'),
    ('/docs', ('GET',), 'docs_page'),
    ('/tool-requests', ('POST',), 'create_tool_request'),
    ('/feedback', ('POST',), 'submit_feedback'),
    ('/reviews', ('POST',), 'submit_review'),
    ('/admin/reviews', ('GET',), 'admin_reviews'),
    ('/marks', ('POST',), 'submit_mark'),
    ('/admin/marks', ('GET',), 'admin_marks'),
    ('/comparisons/next', ('GET',), 'next_comparison'),
    ('/comparisons', ('POST',), 'submit_comparison'),
    ('/feedback/{feedback_id}', ('GET',), 'get_feedback'),
    ('/media', ('POST',), 'host_media'),
    ('/m/{token}', ('GET',), 'serve_media'),
    ('/admin/feedback', ('GET',), 'admin_feedback'),
    ('/hub/tools', ('POST',), 'publish_hub_tool'),
    ('/hub/tools/mine', ('GET',), 'my_hub_tools'),
    ('/hub/tools/{tool_id}', ('GET',), 'get_hub_tool'),
    ('/hub/tools/{tool_id}', ('PUT',), 'update_hub_tool'),
    ('/hub/run', ('POST',), 'run_hub_folder'),
    ('/hub/tools/{tool_id}/earnings', ('GET',), 'hub_tool_earnings'),
    ('/hub/tools/{tool_id}', ('DELETE',), 'retire_hub_tool'),
    ('/hub/tools/{tool_id}', ('PATCH',), 'set_hub_tool_price'),
    ('/hub/tools/{tool_id}/health', ('GET',), 'hub_tool_health'),
    ('/hub/runs/{run_id}', ('GET',), 'hub_run'),
    ('/app/runs/{run_id}', ('GET',), 'dashboard_run_page'),
    ('/hub/{tool_id}', ('GET',), 'hub_page'),
    ('/hub/{tool_id}.md', ('GET',), 'hub_page'),
    ('/auth/github', ('GET',), 'auth_github'),
    ('/auth/github/callback', ('GET',), 'auth_github_callback'),
    ('/auth/google', ('GET',), 'auth_google'),
    ('/auth/google/callback', ('GET',), 'auth_google_callback'),
    ('/auth/google/one-tap/start', ('POST',), 'auth_google_one_tap_start'),
    ('/auth/google/one-tap/callback', ('POST',), 'auth_google_one_tap_callback'),
    ('/auth/social/check', ('GET',), 'auth_social_check_page'),
    ('/auth/social/check', ('POST',), 'auth_social_check'),
    ('/auth/cli/start', ('POST',), 'auth_cli_start'),
    ('/auth/cli/poll', ('GET',), 'auth_cli_poll'),
    ('/auth/github/device/start', ('POST',), 'auth_github_device_start'),
    ('/auth/github/device/poll', ('POST',), 'auth_github_device_poll'),
    ('/auth/cli/orgs', ('GET',), 'auth_cli_orgs'),
    ('/auth/cli/approve', ('POST',), 'auth_cli_approve'),
    ('/auth/setup-code', ('POST',), 'auth_setup_code'),
    ('/auth/setup-code/exchange', ('POST',), 'auth_setup_code_exchange'),
    ('/login', ('GET',), 'login_page'),
    ('/auth/me', ('GET',), 'auth_me'),
    ('/auth/sso/callback', ('GET',), 'sso_callback'),
    ('/auth/sso/discover', ('POST',), 'sso_discover'),
    ('/auth/sso/idp/start', ('GET',), 'sso_idp_start'),
    ('/auth/sso/workos/webhook', ('POST',), 'sso_workos_webhook'),
    ('/auth/sso/{org_slug}/start', ('GET',), 'sso_start'),
    ('/auth/logout', ('POST',), 'auth_logout'),
    ('/auth/email/start', ('POST',), 'auth_email_start'),
    ('/auth/email/verify', ('POST',), 'auth_email_verify'),
    ('/email/unsubscribe', ('GET',), 'unsubscribe_page'),
    ('/email/unsubscribe', ('POST',), 'unsubscribe'),
    ('/auth/invite-signin', ('GET',), 'auth_invite_signin'),
    ('/auth/invite-signin', ('POST',), 'auth_invite_signin_confirm'),
    ('/', ('GET',), 'landing'),
    ('/app', ('GET',), 'dashboard'),
    ('/app/ui/assets/{name}', ('GET',), 'dashboard_asset'),
    ('/app/marketplace/{service}', ('GET',), 'dashboard_marketplace'),
    ('/app/skills/{name}', ('GET',), 'dashboard_skill_page'),
    ('/app/tools/{name}', ('GET',), 'dashboard_tool_page'),
    ('/llms.txt', ('GET',), 'llms_txt'),
    ('/robots.txt', ('GET',), 'robots_txt'),
    ('/sitemap.xml', ('GET',), 'sitemap_xml'),
    ('/7c2e4a91b5d3f8e6treg2026.txt', ('GET',), 'indexnow_key'),
    ('/install.sh', ('GET',), 'install_sh'),
    ('/install.ps1', ('GET',), 'install_ps1'),
    ('/cli/latest', ('GET',), 'cli_latest'),
    ('/cli/latest/{platform}', ('GET',), 'cli_latest_download'),
    ('/cli/events', ('POST',), 'cli_events'),
    ('/i/{code}', ('GET',), 'install_sh_linked'),
    ('/i', ('POST',), 'ad_link_mint'),
    ('/selfhost.sh', ('GET',), 'selfhost_sh'),
    ('/quickstart.md', ('GET',), 'quickstart_md'),
    ('/tutorial.md', ('GET',), 'tutorial_md'),
    ('/tutorial-import-shell.md', ('GET',), 'tutorial_import_shell_md'),
    ('/tutorial-access.md', ('GET',), 'tutorial_access_md'),
    ('/vendor-listing.md', ('GET',), 'vendor_listing_md'),
    ('/vendor-listing', ('GET',), 'vendor_listing_md'),
    ('/integrate.md', ('GET',), 'integrate_md'),
    ('/skill.md', ('GET',), 'skill_md'),
    ('/skills/ugc/SKILL.md', ('GET',), 'make_ugc_skill_md'),
    ('/skills/lead-signals/SKILL.md', ('GET',), 'lead_signals_skill_md'),
    ('/skills/web-access/SKILL.md', ('GET',), 'web_access_skill_md'),
    ('/skills/recruit/SKILL.md', ('GET',), 'recruit_skill_md'),
    ('/skills/doomscroll/SKILL.md', ('GET',), 'doomscroll_skill_md'),
    ('/skills/follower-analysis/SKILL.md', ('GET',), 'follower_analysis_skill_md'),
    ('/skills/review-analysis/SKILL.md', ('GET',), 'review_analysis_skill_md'),
    ('/skills/jev-memory/SKILL.md', ('GET',), 'jev_memory_skill_md'),
    ('/skills/rea-growth/SKILL.md', ('GET',), 'rea_growth_skill_md'),
    ('/skills/rea-marketing/SKILL.md', ('GET',), 'rea_marketing_skill_md'),
    ('/skills/rea-seo/SKILL.md', ('GET',), 'rea_seo_skill_md'),
    ('/skills/ai-ugc-video/SKILL.md', ('GET',), 'ai_ugc_video_skill_md'),
    ('/feedback.md', ('GET',), 'feedback_md'),
    ('/calling.md', ('GET',), 'calling_md'),
    ('/routing.md', ('GET',), 'routing_md'),
    ('/hub.md', ('GET',), 'hub_md'),
    ('/agent-payments.md', ('GET',), 'agent_payments_md'),
    ('/favicon.ico', ('GET',), 'favicon'),
    ('/favicon.svg', ('GET',), 'favicon'),
    ('/tutorial.js', ('GET',), 'tutorial_js'),
    ('/legal.css', ('GET',), 'legal_css'),
    ('/terms', ('GET',), 'terms_page'),
    ('/privacy', ('GET',), 'privacy_page'),
    ('/sheets', ('GET',), 'sheets_page'),
    ('/connectors/claude', ('GET',), 'claude_connector_page'),
    ('/plugins/claude', ('GET',), 'claude_plugin_page'),
    ('/click-id.js', ('GET',), 'click_id_js'),
    ('/captcha.js', ('GET',), 'captcha_js'),
    ('/agent-setup.js', ('GET',), 'agent_setup_js'),
    ('/gtag.js', ('GET',), 'gtag_js'),
    ('/resources', ('GET',), 'moved_page'),
    ('/blog', ('GET',), 'moved_page'),
    ('/blog/claude-code-vs-clay', ('GET',), 'moved_page'),
    ('/blog/jobspipe-and-treg', ('GET',), 'moved_page'),
    ('/blog/job-hunt-agent', ('GET',), 'moved_page'),
    ('/blog/people-search-bench', ('GET',), 'moved_page'),
    ('/blog/security-incident-2026-10-23', ('GET',), 'moved_page'),
    ('/blog/work-email-finding-bench', ('GET',), 'moved_page'),
    ('/last30days', ('GET',), 'moved_page'),
    ('/grokbot', ('GET',), 'moved_page'),
    ('/fable', ('GET',), 'moved_page'),
    ('/astra', ('GET',), 'astra_page'),
    ('/gpt6', ('GET',), 'moved_page'),
    ('/ugc', ('GET',), 'moved_page'),
    ('/aigc', ('GET',), 'moved_page'),
    ('/aeo', ('GET',), 'moved_page'),
    ('/rea-growth', ('GET',), 'moved_page'),
    ('/rea-growth.md', ('GET',), 'moved_page'),
    ('/rea-marketing', ('GET',), 'moved_page'),
    ('/rea-seo', ('GET',), 'moved_page'),
    ('/social-search', ('GET',), 'social_search_redirect'),
    ('/social', ('GET',), 'moved_page'),
    ('/showcase', ('GET',), 'showcase_page'),
    ('/showcase/leaderboard', ('GET',), 'showcase_leaderboard'),
    ('/showcase/votes/me', ('GET',), 'showcase_my_votes'),
    ('/showcase/vote', ('POST',), 'showcase_vote'),
    ('/showcase/my-teams', ('GET',), 'showcase_my_teams'),
    ('/showcase/teams/{org_id}/apps', ('GET',), 'showcase_team_apps'),
    ('/showcase/teams/{org_id}/apps', ('POST',), 'showcase_apply'),
    ('/showcase/apps/{app_id}', ('PATCH',), 'showcase_edit'),
    ('/showcase/apps/{app_id}', ('DELETE',), 'showcase_withdraw'),
    ('/showcase/teams/{org_id}/keys', ('GET',), 'showcase_team_keys'),
    ('/showcase/apps/{app_id}/usage', ('PUT',), 'showcase_set_usage'),
    ('/showcase/apps/{app_id}/remove', ('POST',), 'showcase_remove'),
    ('/admin/showcase/apps', ('GET',), 'staff_queue'),
    ('/admin/showcase/apps/{app_id}', ('GET',), 'staff_app'),
    ('/admin/showcase/apps/{app_id}/approve', ('POST',), 'staff_approve'),
    ('/admin/showcase/apps/{app_id}/reject', ('POST',), 'staff_reject'),
    ('/admin/showcase/apps/{app_id}/hide', ('POST',), 'staff_hide'),
    ('/admin/showcase/apps/{app_id}', ('PATCH',), 'staff_edit'),
    ('/admin/showcase/teams/{org_id}/apps', ('POST',), 'staff_create'),
    ('/admin/showcase/teams/{org_id}', ('GET',), 'staff_team'),
    ('/admin/suppression', ('POST',), 'suppression_add'),
    ('/admin/suppression/check', ('POST',), 'suppression_check'),
    ('/admin/suppression', ('GET',), 'suppression_list'),
    ('/admin/suppression/request', ('POST',), 'suppression_add_request'),
    ('/admin/suppression/request/{request_id}', ('DELETE',), 'suppression_remove_request'),
    ('/admin/suppression/{entry_id}', ('DELETE',), 'suppression_remove'),
    ('/rankings', ('GET',), 'rankings_page'),
    ('/rankings/data/{board}', ('GET',), 'rankings_board'),
    ('/compare', ('GET',), 'compare_hub'),
    ('/compare/{slug}', ('GET',), 'compare_page'),
    ('/admin/images/{kind}', ('POST',), 'staff_upload'),
    ('/admin/images/staging/{key:path}', ('GET',), 'staff_staged_image'),
    ('/images/{kind}', ('POST',), 'upload_image'),
    ('/images/staging/{key:path}', ('GET',), 'staged_image'),
    ('/media-files/{key:path}', ('GET',), 'public_image'),
    ('/me/avatar', ('PUT',), 'set_my_avatar'),
    ('/me/review-offers', ('PUT',), 'set_review_offers'),
    ('/orgs/{org_id}/avatar', ('PUT',), 'set_team_avatar'),
    ('/treg-router', ('GET',), 'legacy_treg_router_page'),
    ('/smart-router', ('GET',), 'treg_router_page'),
    ('/people-search', ('GET',), 'moved_page'),
    ('/start', ('GET',), 'moved_page'),
    ('/leads-signals', ('GET',), 'moved_page'),
    ('/jobs-api', ('GET',), 'moved_page'),
    ('/local-business', ('GET',), 'moved_page'),
    ('/company-api', ('GET',), 'moved_page'),
    ('/reviews', ('GET',), 'moved_page'),
    ('/recruit', ('GET',), 'moved_page'),
    ('/web-access', ('GET',), 'moved_page'),
    ('/doomscroll', ('GET',), 'moved_page'),
    ('/gtm-engineering', ('GET',), 'moved_page'),
    ('/gtm-engineering.md', ('GET',), 'moved_page'),
    ('/ai-ads', ('GET',), 'moved_page'),
    ('/ai-ads.md', ('GET',), 'moved_page'),
    ('/ai-seo', ('GET',), 'moved_page'),
    ('/ai-seo.md', ('GET',), 'moved_page'),
    ('/ai-recruiting', ('GET',), 'moved_page'),
    ('/ai-recruiting.md', ('GET',), 'moved_page'),
    ('/ai-job-search', ('GET',), 'moved_page'),
    ('/ai-job-search.md', ('GET',), 'moved_page'),
    ('/ai-influencer-marketing', ('GET',), 'moved_page'),
    ('/ai-influencer-marketing.md', ('GET',), 'moved_page'),
    ('/follower-analysis', ('GET',), 'follower_analysis_page'),
    ('/follower-analysis/board.json', ('GET',), 'follower_board_json'),
    ('/follower-analysis/board/{handle}.json', ('GET',), 'follower_board_entry'),
    ('/follower-analysis/board', ('POST',), 'follower_board_save'),
    ('/jev', ('GET',), 'jev_page'),
    ('/jev/xboost.json', ('GET',), 'jev_xboost_json'),
    ('/jev/xboost/judge', ('POST',), 'jev_xboost_judge'),
    ('/usecase.css', ('GET',), 'usecase_css'),
    ('/oauth/register', ('POST',), 'oauth_register'),
    ('/oauth/authorize', ('GET',), 'oauth_authorize'),
    ('/oauth/authorize', ('POST',), 'oauth_authorize_approve'),
    ('/oauth/revoke', ('POST',), 'oauth_revoke'),
    ('/oauth/token', ('POST',), 'oauth_token'),
    ('/.well-known/oauth-protected-resource', ('GET',), 'oauth_protected_resource'),
    ('/.well-known/oauth-authorization-server', ('GET',), 'oauth_authorization_server'),
    ('/.well-known/openai-apps-challenge', ('GET',), 'openai_apps_challenge'),
    ('/.well-known/security.txt', ('GET',), 'security_txt'),
    ('/.well-known/skills/index.json', ('GET',), 'well_known_skills_index'),
    ('/.well-known/skills/treg/SKILL.md', ('GET',), 'well_known_skill_md'),
    ('/.well-known/skills/make-ugc/SKILL.md', ('GET',), 'well_known_make_ugc_md'),
    ('/.well-known/skills/lead-signals/SKILL.md', ('GET',), 'well_known_lead_signals_md'),
    ('/.well-known/skills/web-access/SKILL.md', ('GET',), 'well_known_web_access_md'),
    ('/.well-known/skills/recruit/SKILL.md', ('GET',), 'well_known_recruit_md'),
    ('/.well-known/skills/doomscroll/SKILL.md', ('GET',), 'well_known_doomscroll_md'),
    ('/.well-known/skills/follower-analysis/SKILL.md', ('GET',), 'well_known_follower_analysis_md'),
    ('/.well-known/skills/review-analysis/SKILL.md', ('GET',), 'well_known_review_analysis_md'),
    ('/connect-demo', ('GET',), 'connect_demo_page'),
    ('/connect-demo/callback', ('GET',), 'connect_demo_callback'),
    ('/help', ('GET',), 'support_page'),
    ('/contact', ('GET',), 'support_page'),
    ('/support', ('GET',), 'support_page'),
    ('/tutorial', ('GET',), 'tutorial_page'),
    ('/auth/cli-token', ('GET',), 'auth_cli_token'),
    ('/auth/revoke-tokens', ('POST',), 'auth_revoke_tokens'),
    ('/orgs', ('POST',), 'create_org'),
    ('/oauth/grants', ('GET',), 'oauth_grants'),
    ('/oauth/grants/{family_id}/team', ('POST',), 'oauth_grant_set_team'),
    ('/vendor-console/me', ('GET',), 'vendor_console_me'),
    ('/orgs', ('GET',), 'list_orgs'),
    ('/home', ('GET',), 'home'),
    ('/orgs/{org_id}/invites', ('POST',), 'create_invite'),
    ('/invites/accept', ('POST',), 'accept_invite'),
    ('/invites/mine', ('GET',), 'my_invites'),
    ('/onboard/demo', ('POST',), 'onboard_demo'),
    ('/onboard/skip', ('POST',), 'onboard_skip'),
    ('/onboard/reset', ('POST',), 'onboard_reset'),
    ('/onboard/team', ('POST',), 'onboard_team'),
    ('/onboard/seed-tool', ('POST',), 'onboard_seed_tool'),
    ('/onboard/accept-teammate', ('POST',), 'onboard_accept_teammate'),
    ('/invites/{invite_id}/accept', ('POST',), 'accept_my_invite'),
    ('/orgs/{org_id}/invites', ('GET',), 'list_invites'),
    ('/orgs/{org_id}/invites/{invite_id}', ('DELETE',), 'revoke_invite'),
    ('/orgs/{org_id}/members', ('GET',), 'list_members'),
    ('/orgs/{org_id}/admins', ('GET',), 'list_admins'),
    ('/orgs/{org_id}/usage', ('GET',), 'org_usage'),
    ('/orgs/{org_id}/usage/spend', ('GET',), 'usage_spend'),
    ('/orgs/{org_id}/balance', ('GET',), 'org_balance'),
    ('/orgs/{org_id}/tag-keys', ('GET',), 'list_tag_keys'),
    ('/orgs/{org_id}/usage/by-tag', ('GET',), 'usage_by_tag'),
    ('/orgs/{org_id}/settings', ('GET',), 'get_org_settings'),
    ('/orgs/{org_id}/settings', ('PATCH',), 'set_org_settings'),
    ('/orgs/{org_id}/budgets', ('GET',), 'list_tag_budgets'),
    ('/orgs/{org_id}/budgets/{dim}', ('PUT',), 'set_tag_default'),
    ('/orgs/{org_id}/budgets/{dim}/{val}', ('PUT',), 'set_tag_budget'),
    ('/orgs/{org_id}/budgets/{dim}/{val}', ('DELETE',), 'delete_tag_budget'),
    ('/billing', ('GET',), 'billing_get'),
    ('/billing/topup', ('POST',), 'billing_topup'),
    ('/billing/autotopup', ('POST',), 'billing_autotopup'),
    ('/billing/history', ('GET',), 'billing_history'),
    ('/billing/portal', ('POST',), 'billing_portal'),
    ('/referrals', ('GET',), 'my_referrals'),
    ('/referrals/code', ('POST',), 'mint_referral_code'),
    ('/billing/stripe/webhook', ('POST',), 'billing_stripe_webhook'),
    ('/team-accounts/agentline/events', ('POST',), 'agentline_team_account_events'),
    ('/orgs/{org_id}/sso', ('GET',), 'sso_status'),
    ('/orgs/{org_id}/sso/domains', ('GET',), 'sso_domains'),
    ('/orgs/{org_id}/sso/blocked', ('GET',), 'sso_blocked_members'),
    ('/orgs/{org_id}/sso/blocked/{user_id}/restore', ('POST',), 'sso_restore_member'),
    ('/orgs/{org_id}/sso/checkout', ('POST',), 'sso_checkout'),
    ('/orgs/{org_id}/sso/cancel', ('POST',), 'sso_cancel'),
    ('/orgs/{org_id}/sso/enforce', ('POST',), 'sso_enforce'),
    ('/orgs/{org_id}/sso/invite-it', ('POST',), 'sso_invite_it'),
    ('/orgs/{org_id}/sso/setup/{intent}', ('POST',), 'sso_setup'),
    ('/orgs/{org_id}/members/{user_id}/cap', ('PATCH',), 'set_member_cap'),
    ('/orgs/{org_id}/members/{user_id}/spend-cap', ('PATCH',), 'set_member_spend_cap'),
    ('/orgs/{org_id}/members/{user_id}/access', ('PATCH',), 'set_member_access'),
    ('/usage/me', ('GET',), 'my_usage'),
    ('/orgs/{org_id}/members/{user_id}', ('DELETE',), 'remove_member'),
    ('/orgs/{org_id}/members/{user_id}', ('PATCH',), 'set_member_role'),
    ('/orgs/{org_id}/leave', ('POST',), 'leave_org'),
    ('/orgs/{org_id}', ('DELETE',), 'delete_org'),
    ('/orgs/{org_id}', ('PATCH',), 'rename_org'),
    ('/orgs/{org_id}/agents', ('POST',), 'create_agent'),
    ('/orgs/{org_id}/agents', ('GET',), 'list_agents'),
    ('/orgs/{org_id}/agents/{user_id}/connection', ('GET',), 'agent_connection'),
    ('/orgs/{org_id}/first-call', ('GET',), 'team_first_call'),
    ('/agents/checkin', ('POST',), 'agent_checkin'),
    ('/orgs/{org_id}/agents/observed', ('GET',), 'list_observed_agents'),
    ('/orgs/{org_id}/agents/{user_id}', ('DELETE',), 'revoke_agent'),
    ('/orgs/{org_id}/api-keys', ('GET',), 'list_api_keys'),
    ('/orgs/{org_id}/api-keys/spend', ('GET',), 'api_key_spend'),
    ('/orgs/{org_id}/api-keys', ('POST',), 'create_api_key'),
    ('/orgs/{org_id}/api-keys/{key_id}', ('PATCH',), 'rename_api_key'),
    ('/orgs/{org_id}/api-keys/{key_id}/disable', ('POST',), 'disable_api_key'),
    ('/orgs/{org_id}/api-keys/{key_id}/enable', ('POST',), 'enable_api_key'),
    ('/orgs/{org_id}/api-keys/{key_id}/revoke', ('POST',), 'revoke_api_key'),
    ('/orgs/{org_id}/api-keys/{key_id}/rotate', ('POST',), 'rotate_api_key'),
    ('/orgs/{org_id}/api-keys/{key_id}/hide', ('POST',), 'hide_api_key'),
    ('/orgs/{org_id}/api-keys/{key_id}/events', ('GET',), 'list_api_key_events'),
    ('/orgs/{org_id}/provider-resources', ('GET',), 'list_provider_resources'),
    ('/orgs/{org_id}/provider-resources/status', ('GET',), 'provider_resource_statuses'),
    ('/orgs/{org_id}/projects', ('POST',), 'create_project'),
    ('/orgs/{org_id}/projects', ('GET',), 'list_projects'),
    ('/orgs/{org_id}/projects/{project_id}', ('DELETE',), 'delete_project'),
    ('/orgs/{org_id}/pins', ('GET',), 'list_capability_pins'),
    ('/orgs/{org_id}/pins', ('POST',), 'set_capability_pin'),
    ('/orgs/{org_id}/pins', ('DELETE',), 'clear_capability_pin'),
    ('/orgs/{org_id}/deny', ('POST',), 'create_deny_rule'),
    ('/orgs/{org_id}/deny', ('GET',), 'list_deny_rules'),
    ('/orgs/{org_id}/policy/cli-deny', ('GET',), 'list_cli_deny'),
    ('/orgs/{org_id}/deny/{rule_id}', ('DELETE',), 'delete_deny_rule'),
    ('/secrets', ('POST',), 'create_secret'),
    ('/secrets', ('GET',), 'list_secrets'),
    ('/secrets/{secret_id}', ('PATCH',), 'update_secret'),
    ('/secrets/{secret_id}', ('DELETE',), 'delete_secret'),
    ('/tools', ('POST',), 'create_tool'),
    ('/tools', ('GET',), 'list_tools'),
    ('/tools/by-name/{name}', ('GET',), 'get_tool_by_name'),
    ('/tools/{tool_id}', ('PATCH',), 'update_tool'),
    ('/tools/{tool_id}', ('DELETE',), 'delete_tool'),
    ('/tools/{name}/grant', ('POST',), 'grant_local_run'),
    ('/tools/{name}/run-report', ('POST',), 'report_local_run'),
    ('/skills', ('POST',), 'register_skill'),
    ('/skills/analyze', ('POST',), 'analyze_skill_folder'),
    ('/skills/import', ('POST',), 'import_skill_folder'),
    ('/bundles', ('GET',), 'list_bundles'),
    ('/bundles/by-name/{name}', ('GET',), 'get_bundle_by_name'),
    ('/bundles/{bundle_id}', ('GET',), 'get_bundle'),
    ('/bundles/{bundle_id}', ('PATCH',), 'update_bundle'),
    ('/bundles/{bundle_id}', ('DELETE',), 'delete_bundle'),
    ('/calls', ('GET',), 'list_calls'),
    ('/calls/{call_id}/result', ('GET',), 'get_call_result'),
    ('/calls/{call_ref}', ('GET',), 'get_call'),
    ('/runs', ('GET',), 'list_runs'),
    ('/activity', ('GET',), 'activity_feed'),
    ('/oauth/providers', ('GET',), 'oauth_providers_list'),
    ('/oauth/start', ('POST',), 'oauth_start'),
    ('/end-users/{external_id}/connect', ('POST',), 'end_user_connect'),
    ('/end-users', ('GET',), 'end_users_list'),
    ('/oauth/pick', ('GET',), 'oauth_pick_page'),
    ('/oauth/pick', ('POST',), 'oauth_pick'),
    ('/end-users/{external_id}', ('GET',), 'end_user_detail'),
    ('/end-users/{external_id}/limits', ('PUT',), 'end_user_limits'),
    ('/end-users/{external_id}/connections/{provider}', ('DELETE',), 'end_user_connection_remove'),
    ('/end-users/{external_id}', ('DELETE',), 'end_user_remove'),
    ('/oauth/callback', ('GET',), 'oauth_callback'),
    ('/connections', ('GET',), 'list_connections'),
    ('/connections/{secret_id}/resources', ('GET',), 'connection_resources'),
    ('/connections/{secret_id}/resource', ('POST',), 'set_connection_resource'),
    ('/connections/token', ('POST',), 'connect_with_token'),
    ('/connections/{secret_id}/extra-credential', ('POST',), 'set_extra_credential'),
    ('/connections/{secret_id}', ('DELETE',), 'revoke_connection'),
    ('/connections/{secret_id}', ('PATCH',), 'rename_connection'),
    ('/oauth/status/{state}', ('GET',), 'oauth_status'),
    ('/health/run', ('POST',), 'run_health'),
    ('/health', ('GET',), 'get_health'),
    ('/admin/stats', ('GET',), 'admin_stats'),
    ('/admin/orgs', ('GET',), 'admin_orgs'),
    ('/admin/orgs/{org_id}', ('GET',), 'admin_org_detail'),
    ('/admin/users', ('GET',), 'admin_users'),
    ('/admin/tools', ('GET',), 'admin_tools'),
    ('/admin/hub/listings', ('GET',), 'admin_hub_listings'),
    ('/admin/hub/listings/{tool_id}', ('POST',), 'admin_hub_listing_decide'),
    ('/admin/hub/updates', ('GET',), 'admin_hub_updates'),
    ('/admin/hub/updates/{tool_id}', ('POST',), 'admin_hub_update_decide'),
    ('/admin/calls', ('GET',), 'admin_calls'),
    ('/admin/shadow', ('GET',), 'admin_shadow'),
    ('/admin/share', ('GET',), 'admin_share'),
    ('/admin/daily', ('GET',), 'admin_daily'),
    ('/admin/errors', ('GET',), 'admin_errors'),
    ('/admin/health', ('GET',), 'admin_health'),
    ('/admin/kv', ('GET',), 'admin_kv'),
    ('/admin/users/{user_id}/superadmin', ('POST',), 'admin_set_superadmin'),
    ('/admin/users/{user_id}/suspend', ('POST',), 'admin_suspend_user'),
    ('/admin/users/{user_id}/deletion-plan', ('GET',), 'admin_user_deletion_plan'),
    ('/admin/users/{user_id}', ('DELETE',), 'admin_delete_user'),
    ('/admin/orgs/{org_id}/suspend', ('POST',), 'admin_suspend_org'),
    ('/admin/orgs/{org_id}/end-users', ('POST',), 'admin_set_end_users'),
    ('/admin/orgs/{org_id}', ('DELETE',), 'admin_delete_org'),
    ('/admin/orgs/{org_id}/credit', ('POST',), 'admin_credit_org'),
    ('/admin/promo-campaigns', ('POST',), 'admin_create_promo_campaign'),
    ('/admin/promo-campaigns/{code}', ('PATCH',), 'admin_change_promo_campaign'),
    ('/admin/promo-campaigns', ('GET',), 'admin_promo_campaigns'),
    ('/admin/reconcile/drift', ('GET',), 'admin_reconcile_drift'),
    ('/admin/reconcile/spend', ('GET',), 'admin_reconcile_spend'),
    ('/admin/reconcile/repeats', ('GET',), 'admin_reconcile_repeats'),
    ('/admin/reconcile/asynctasks', ('GET',), 'admin_reconcile_asynctasks'),
    ('/admin/archive', ('GET',), 'admin_archive'),
    ('/admin/archive/keys', ('GET',), 'admin_archive_keys'),
    ('/admin/archive/body', ('GET',), 'admin_archive_body'),
    ('/admin/archive/call', ('GET',), 'admin_archive_call'),
    ('/admin/referrals', ('GET',), 'admin_referrals'),
    ('/admin/referrals/users', ('GET',), 'admin_referral_user_by_email'),
    ('/admin/referrals/users/{user_id}', ('GET',), 'admin_referral_user'),
    ('/admin/referrals/users/{user_id}/affiliate', ('PUT',), 'admin_set_referral_affiliate'),
    ('/catalog/endpoints/{endpoint_id}/access', ('GET',), 'catalog_endpoint_access'),
    ('/catalog/endpoints/access', ('POST',), 'catalog_endpoints_access'),
    ('/run', ('POST',), 'run_tool_server'),
})
_DATAPLANE_ROUTE_KEYS: frozenset[RouteKey] = frozenset({
    ("/call/{rest:path}", ("DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"), "call_tool"),
    ("/agentpay/credit", ("GET",), "agent_payment_credit"),
    ("/table/{rest:path}", ("DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"), "table_tool"),
    ("/tasks/{call_id}", ("POST",), "task_submission"),
    ("/tasks/{call_id}", ("GET",), "task_look"),
    # MCP is calling traffic, so its mount and its RFC 9728 resource metadata belong to the
    # dataplane. Token issuance (consent, /oauth/*) stays on control; the dataplane only validates.
    ('/.well-known/oauth-protected-resource/mcp', ('GET',), 'oauth_protected_resource'),
    ('/.well-known/oauth-protected-resource/mcp/', ('GET',), 'oauth_protected_resource'),
    ('/.well-known/oauth-protected-resource/mcp/v2', ('GET',), 'oauth_protected_resource'),
    ('/.well-known/oauth-protected-resource/mcp/v2/', ('GET',), 'oauth_protected_resource'),
})

ROLE_BACKGROUND_TASKS: dict[AppRole, tuple[str, ...]] = {
    "all": ("treg.adsconv.worker", "treg.application.affiliates.worker",
           "treg.application.allowance_sweep.worker"),
    "dataplane": (),
    "control": ("treg.adsconv.worker", "treg.application.affiliates.worker",
               "treg.application.allowance_sweep.worker"),
}
ROLE_STARTUP_CHECKS: dict[AppRole, tuple[str, ...]] = {
    "all": (
        "treg.infra.db.verify_db",
        "app.state.http",
        "treg.mcp.mcp_lifespan",
    ),
    "dataplane": (
        "treg.infra.db.verify_db",
        "app.state.http",
        "treg.mcp.mcp_lifespan",
    ),
    "control": (
        "treg.infra.db.verify_db",
        "app.state.http",
    ),
}

_STATIC_ANCHOR = ("/auth/cli-token", ("GET",), "auth_cli_token")

try:
    from . import mcp as _mcp
except ImportError:
    _mcp = None


class _ImmutableStatic(StaticFiles):
    """Static files whose version-stamped names can be cached permanently."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


class _DayStatic(StaticFiles):
    """Static files kept under stable names (vendor and platform logos): a day's cache, so a page
    that shows every logo (/search) does not revalidate each one on every visit."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "public, max-age=86400"
        return response


class _MediaStatic(StaticFiles):
    """Page media under stable, unversioned names (`/media/<page>/...`). With no Cache-Control a
    browser applies a heuristic lifetime and never revalidates, so a page's edited script or
    stylesheet would keep running old code against new HTML. Code and text therefore revalidate
    on every use (`no-cache`; the ETag makes that a 304), and images and fonts, which a page only
    ever swaps by renaming, keep a day's cache like the logos.

    Video is not here: `page_media` names its copy in the public media bucket, and the path
    redirects there. The redirect is short-lived because the copy's key changes with its bytes."""

    _REVALIDATE = frozenset({".js", ".mjs", ".css", ".html", ".json", ".md", ".txt"})

    async def get_response(self, path, scope):
        key = page_media.manifest().get(Path(path).as_posix())
        if key:
            return RedirectResponse(images.public_url(key), status_code=302,
                                    headers={"Cache-Control": "public, max-age=300"})
        return await super().get_response(path, scope)

    def file_response(self, full_path, *args, **kwargs):
        response = super().file_response(full_path, *args, **kwargs)
        revalidate = Path(full_path).suffix.lower() in self._REVALIDATE
        response.headers["Cache-Control"] = "no-cache" if revalidate else "public, max-age=86400"
        return response


def _route_key(route: APIRoute) -> RouteKey:
    return route.path, tuple(sorted(route.methods)), route.name


def _owned_routes(api_module, role: AppRole) -> list[APIRoute]:
    routes = [route for route in api_module.router.routes if isinstance(route, APIRoute)]
    keys = [_route_key(route) for route in routes]
    known = _CONTROL_ROUTE_KEYS | _DATAPLANE_ROUTE_KEYS
    actual = set(keys)
    overlap = _CONTROL_ROUTE_KEYS & _DATAPLANE_ROUTE_KEYS
    missing = actual - known
    stale = known - actual
    duplicates = {key for key in keys if keys.count(key) > 1}
    if overlap or missing or stale or duplicates:
        raise RuntimeError(
            "invalid app role route ownership: "
            f"overlap={sorted(overlap)!r}, missing={sorted(missing)!r}, "
            f"stale={sorted(stale)!r}, duplicates={sorted(duplicates)!r}"
        )

    selected = {
        "all": known,
        "dataplane": _DATAPLANE_ROUTE_KEYS,
        "control": _CONTROL_ROUTE_KEYS,
    }[role]
    return [route for route in routes if _route_key(route) in selected]


def _include_routes(app: FastAPI, routes: Sequence[APIRoute]) -> None:
    if not routes:
        return
    for route in routes:
        cloned = copy(route)
        cloned.dependency_overrides_provider = app
        cloned.app = view_routes.wrap(cloned.endpoint, request_response(cloned.get_route_handler()))
        app.router.routes.append(cloned)


def _mount_static(app: FastAPI, api_module) -> None:
    if api_module._LOGO_DIR.exists():
        app.mount("/logos", _DayStatic(directory=str(api_module._LOGO_DIR)), name="logos")
    if api_module._MEDIA_DIR.exists():
        app.mount("/media", _MediaStatic(directory=str(api_module._MEDIA_DIR)), name="media")
    if api_module._TOUR_DIR.exists():
        app.mount(
            "/dashboard-tour",
            StaticFiles(directory=str(api_module._TOUR_DIR), html=True),
            name="dashboard-tour",
        )
    if api_module._VENDOR_DIR.exists():
        app.mount(
            "/vendor",
            _ImmutableStatic(directory=str(api_module._VENDOR_DIR)),
            name="vendor",
        )


def _include_role_routes(app: FastAPI, api_module, role: AppRole) -> None:
    pending: list[APIRoute] = []
    for route in _owned_routes(api_module, role):
        if role != "dataplane" and _route_key(route) == _STATIC_ANCHOR:
            _include_routes(app, pending)
            pending = []
            _mount_static(app, api_module)
        pending.append(route)
    _include_routes(app, pending)


def _openapi_operation_routes(routes: Sequence[BaseRoute], widened: set[int]) -> list[BaseRoute]:
    """One schema view per documented operation, leaving the live routes untouched.

    A widened GET route answers HEAD, but advertising it would duplicate every operation. A route
    declaring several methods (the /call relay) is one FastAPI operation id for all of them, taken
    from whichever method the set yields first; split it into per-method copies with their own ids.
    """
    result: list[BaseRoute] = []
    for route in routes:
        if not isinstance(route, APIRoute):
            result.append(route)
            continue
        methods = {"GET"} if id(route) in widened else route.methods
        if methods == route.methods and len(methods) == 1:
            result.append(route)
            continue
        base_id = re.sub(r"\W", "_", f"{route.name}{route.path_format}")
        for method in sorted(methods):
            view = copy(route)
            view.methods = {method}
            if len(methods) > 1 and route.operation_id is None:
                view.unique_id = f"{base_id}_{method.lower()}"
            result.append(view)
    return result


def _install_head_and_openapi(app: FastAPI) -> None:
    """Answer HEAD wherever GET works without advertising duplicate OpenAPI operations."""
    widened: set[int] = set()
    for route in app.routes:
        if isinstance(route, APIRoute) and route.methods == {"GET"}:
            route.methods = {"GET", "HEAD"}
            widened.add(id(route))

    fastapi_openapi = app.openapi

    def openapi_by_operation():
        if app.openapi_schema:
            return app.openapi_schema
        live = app.router.routes
        # Synchronous and awaited nowhere, so no request is routed against the schema view.
        app.router.routes = _openapi_operation_routes(live, widened)
        try:
            app.openapi_schema = fastapi_openapi()
        finally:
            app.router.routes = live
        return app.openapi_schema

    app.openapi = openapi_by_operation


def _route_manifest(routes: Sequence[BaseRoute]) -> list[str]:
    result = []
    for route in routes:
        if isinstance(route, Mount):
            result.append(f"MOUNT {route.path}")
            continue
        methods = ",".join(sorted(getattr(route, "methods", ()) or ()))
        result.append(f"{methods} {route.path}")
    return result


_POOL_GAUGE_SAMPLE_S = 1.0
_POOL_GAUGE_EMIT_S = 60.0


def _emit_money_timings() -> None:
    """One bounded aggregate and at most one slow sample per operation/window, with no DB I/O."""
    try:
        for props, slowest in money_timing.snapshot():
            analytics.capture(analytics.SERVER_DISTINCT_ID, "money_operation_gauge", props)
            if slowest is not None:
                logging.getLogger("treg.ledger").warning(
                    "slow money session sample %s", json.dumps({
                        "operation": props["operation"],
                        "process_instance": props["process_instance"], **slowest,
                    }, separators=(",", ":")))
    except Exception:  # noqa: BLE001 - diagnostics must not break a gauge or shutdown
        pass
    from .infra.money_admission_reporting import emit_snapshot
    emit_snapshot(role="web")


async def pool_gauge(*, sample_s: float = _POOL_GAUGE_SAMPLE_S,
                     emit_s: float = _POOL_GAUGE_EMIT_S) -> None:
    """Every minute, one `db_pool_gauge` event: the peak connections each pool had checked out in
    that minute, next to its capacity. The reading behind `TREG_DB_POOL_OVERRIDES`: a pool whose
    peak sits at capacity is one whose waiters are timing out (api: `503 treg_saturated`;
    background: an audit or archive row dropped after `pool_timeout`), and a pool whose peak never
    nears it is holding connections nothing uses. Sampling is a counter read, no I/O; a bad pass
    never kills the loop. Telemetry, not a database consumer - so it is not in
    `ROLE_BACKGROUND_TASKS` and runs in every role."""
    from .infra.db import fold_pool_peaks, pool_snapshot
    peaks: dict[str, int] = {}
    samples = 0
    opened = time.monotonic()
    while True:
        try:
            fold_pool_peaks(peaks, pool_snapshot())
            samples += 1
            if time.monotonic() - opened >= emit_s:
                snapshot = pool_snapshot()
                props: dict = {"samples": samples, "window_s": round(time.monotonic() - opened),
                               "process_instance": money_timing.PROCESS_INSTANCE}
                for name, row in snapshot.items():
                    props[f"{name}_peak"] = peaks.get(name, 0)
                    props[f"{name}_capacity"] = row["capacity"]
                    props[f"{name}_headroom"] = row["capacity"] - peaks.get(name, 0)
                if snapshot:
                    analytics.capture(analytics.SERVER_DISTINCT_ID, "db_pool_gauge", props)
                _emit_money_timings()
                peaks, samples, opened = {}, 0, time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger("treg").exception("db pool gauge pass failed")
        await asyncio.sleep(sample_s)


def configure_key_usage() -> None:
    from .application import callers
    from .domain.identity import api_keys

    api_keys.configure_last_used_writer(callers.write_last_used)


def configure_provider_labels() -> None:
    """Composition seam: search reads a provider's display name through the catalog domain's hook,
    so the domain never imports the provider registry."""
    from . import oauth_providers
    from .domain.catalog import store as catalog_store

    def label(service: str) -> str:
        p = oauth_providers.get(service)
        return p.display_name if p else service
    catalog_store.configure_provider_labels(label)


def check_sponsored_endpoints() -> None:
    """Startup check: a sponsored endpoint the extensions listed that the catalog cannot open stops
    treg here, instead of deploying as an endpoint that silently stays closed. The catalog is parsed
    from the files shipped with treg once per process, so the set cannot go stale before a restart.
    One whose provider has no platform key here is a deployment fact, not a wrong list: it is logged
    once at error level and closed in the pools for the life of the process, and treg starts."""
    pools = policy.registry.sponsor_pools
    listed = {e for pool in pools for e in pool.endpoints}
    routes = {route: children for pool in pools for route, children in pool.routes.items()}
    if endpoints := listed | {e for children in routes.values() for e in children}:
        from .application.call import sponsored as sponsored_call
        from .domain.catalog import sponsored
        from .domain.catalog import store as catalog_store
        cat = catalog_store.load()
        sponsored.check_sponsored_endpoints(listed, cat, sponsored_call.unservable, routes)
        if closed := sponsored_call.without_platform_key(endpoints, cat):
            logging.getLogger("treg").error(
                "event=sponsored_endpoints_closed reason=no_platform_key endpoints=%s",
                ", ".join(f"{e} ({provider})" for e, provider in closed.items()))
            policy.registry.close_sponsored_endpoints(closed)


def configure_table_price() -> None:
    """Composition seam: the catalog quotes a price table at what the call runtime's pricer holds
    for its default request, so the domain never imports the call runtime."""
    from .application.call import cost as call_cost
    from .domain.catalog import store as catalog_store

    catalog_store.configure_table_price(call_cost.table_price)


def configure_agent_payments() -> None:
    """Composition seam: the payment rails the settings turn on. The protocol SDKs load only here,
    and only when the feature is on (docs/context/architecture/agent-payments.md)."""
    from urllib.parse import urlsplit

    from .application import agent_payments

    s = get_settings()
    s.check_agent_payments()
    rails = []
    if s.agent_payments_enabled:
        if s.agent_payments_mpp_enabled:
            from .infra.agent_payments.tempo import MppTempoRail

            rails.append(MppTempoRail(
                secret=s.agent_payments_secret,
                realm=s.agent_payments_realm or urlsplit(s.public_url).hostname or "treg",
                recipient=s.agent_payments_tempo_recipient,
                chain_id=s.agent_payments_tempo_chain_id,
                rpc_url=s.agent_payments_tempo_rpc_url,
                rpc_api_key=s.agent_payments_tempo_rpc_api_key,
                currency=s.agent_payments_tempo_currency,
                challenge_ttl_s=s.agent_payments_mpp_challenge_ttl_s,
                store=agent_payments.ReplayStore()))
        if s.agent_payments_x402_enabled:
            from .infra.agent_payments.x402 import X402Rail

            rails.append(X402Rail(
                pay_to=s.agent_payments_x402_pay_to, network=s.agent_payments_x402_network,
                asset=s.agent_payments_x402_asset, asset_name=s.agent_payments_x402_asset_name,
                asset_version=s.agent_payments_x402_asset_version,
                facilitator_url=s.agent_payments_x402_facilitator_url,
                max_timeout_s=s.agent_payments_x402_max_timeout_s,
                rpc_url=s.agent_payments_x402_rpc_url,
                cdp_api_key_id=s.agent_payments_x402_cdp_api_key_id,
                cdp_api_key_secret=s.agent_payments_x402_cdp_api_key_secret,
                tempo_settlement=s.agent_payments_x402_tempo_settlement,
                tempo_api_key=s.agent_payments_x402_tempo_key,
                block_tag=s.agent_payments_x402_block_tag, origin=s.public_url))
        if s.agent_payments_nano_enabled:
            from .infra.agent_payments.nano import NanoRail

            rails.append(NanoRail(
                pay_to=s.agent_payments_nano_pay_to, secret=s.agent_payments_secret,
                xno_per_usd=s.agent_payments_nano_xno_per_usd,
                node_url=s.agent_payments_nano_node_url,
                challenge_ttl_s=s.agent_payments_nano_challenge_ttl_s))
    agent_payments.configure(rails)


def configure_archive_object_store(store) -> None:
    """Composition seam shared by startup and in-memory tests. Find's card vectors share the store."""
    from . import archive_bodies
    from .application import find_index
    archive_bodies.configure(store)
    find_index.configure(store)


@asynccontextmanager
async def archive_object_store(injected=None):
    from . import archive_bodies
    from .infra.object_store import open_r2

    enabled = archive_bodies.validate_configuration()
    opener = open_r2(get_settings()) if enabled and injected is None else nullcontext(injected)
    async with opener as store:
        configure_archive_object_store(store)
        try:
            yield
        finally:
            configure_archive_object_store(None)


def upstream_http_client() -> httpx.AsyncClient:
    """The shared client for calls, health probes, webhooks and OAuth token requests."""
    s = get_settings()
    limits = httpx.Limits(max_keepalive_connections=s.upstream_max_keepalive_connections,
                          max_connections=s.upstream_max_connections)
    return httpx.AsyncClient(
        transport=ssrf.pinned_transport(limits=limits, trust_env=False),
        trust_env=False,
        timeout=httpx.Timeout(float(s.call_timeout_s), connect=s.upstream_connect_timeout_s,
                              pool=s.upstream_pool_timeout_s),
        # what a provider sees when no caller header says otherwise, never python-httpx/x
        headers={"User-Agent": TREG_USER_AGENT},
    )


@contextmanager
def frozen_startup_heap() -> Iterator[None]:
    # CPython 3.12 puts immortal tuples in the permanent generation on its own.
    # An explicit freeze also takes sys.modules out of the generations gc.get_objects() visits.
    if gc.get_freeze_count() and not any(obj is sys.modules for obj in gc.get_objects()):
        yield
        return
    gc.collect()
    gc.freeze()
    try:
        yield
    finally:
        gc.unfreeze()


def _lifespan(role: AppRole):
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        apply_access_log(get_settings().access_log)
        async with (request_cpu.metering(get_settings().request_cpu_log),
                    archive_object_store(getattr(app.state, "archive_object_store", None))):
            media.validate_configuration()
            idempotency.validate_configuration()
            call_object_writer.validate_configuration()
            await verify_db()
            log_connection_budget()
            announce_process(role)
            if kv.configured() and not await kv.store().ping():
                # Not fatal: the store's tenants fail closed (infra/kv.py). Loud, because until it
                # answers no team receives a review invitation. /admin/kv shows the live state.
                logging.getLogger("treg").warning("kv configured but unreachable at startup")
            # Published route rules (docs/context/architecture/route-rules.md) are read once before
            # serving, so a new worker's first calls do not fall back to the YAML order.
            from .application.call import route_rules as route_rules_app
            await route_rules_app.warm()
            from .application.call import segment_lookup
            await segment_lookup.warm()
            from .application.call import suppression as suppression_app
            await suppression_app.warm()
            from .application import public_skills
            await public_skills.warm()
            # Targeted review invitations read their per-endpoint counts once before serving.
            from .application import review_targets
            await review_targets.warm()

            app.state.http = upstream_http_client()
            app.state.sponsored_forward = sponsored_forward.client()
            ads_task = (
                asyncio.create_task(adsconv.worker(background_session_maker, app.state.http))
                if ROLE_BACKGROUND_TASKS[role] and adsconv.enabled()
                else None
            )
            from .application import affiliates
            affiliate_task = (
                asyncio.create_task(affiliates.worker(app.state.http))
                if ROLE_BACKGROUND_TASKS[role] and affiliates.enabled()
                else None
            )
            gauge_task = asyncio.create_task(pool_gauge()) if analytics.enabled() else None
            from .infra.db import trim_idle_connections
            trim_task = asyncio.create_task(trim_idle_connections())
            memory_task = asyncio.create_task(process_memory.report())
            suppression_task = (asyncio.create_task(suppression_app.keep_fresh())
                                if suppression_app.enabled() else None)
            segment_lookup_task = (asyncio.create_task(segment_lookup.keep_fresh())
                                     if segment_lookup.enabled() else None)
            skills_task = asyncio.create_task(public_skills.keep_fresh()) if public_skills.enabled() else None
            # Idle allowance holds go back to the balance (money.md "Allowance"). Runs wherever
            # background work runs, listed teams or not: a hold outlives its team's listing.
            from .application import allowance_sweep
            allowance_task = (
                asyncio.create_task(allowance_sweep.worker())
                if ROLE_BACKGROUND_TASKS[role] else None
            )
            # Local transaction diagnostics run even when the analytics transport is disabled.
            trace_runner = start_money_trace(role=role)
            # The pruner (profit-shaped shelf clearing — see archive.prune_once): runs wherever the
            # archive records, bounded per pass; archive_prune_batch=0 disables it.
            prune_task = (
                asyncio.create_task(archive.prune_worker())
                if ROLE_BACKGROUND_TASKS[role] and archive.prune_enabled()
                else None
            )
            # Find's card vectors (docs/context/architecture/find.md): built now, in the background,
            # instead of by the first find after a deploy; off without an embedding key.
            find_task = asyncio.create_task(find_index.warm()) if find_index.enabled() else None
            from .domain.capacity import rate_observe
            rate_task = asyncio.create_task(rate_observe.flush_worker()) if rate_observe.enabled() else None
            for name in rate_observe.unknown_enforced_names():
                logging.getLogger("treg").warning("event=provider_rate_enforce_unknown name=%s", name)
            endpoint_observations = app.state.endpoint_observation_reader
            routed_call.configure_endpoint_observation_reader(endpoint_observations)
            # Measured verdict quality for X-Treg-Route-Decisive; unset settings keep price order.
            from .infra import route_quality
            try:
                quality_reader = route_quality.from_settings(get_settings())
            except Exception:  # a bad quality config must never stop serving; the header keeps price order
                logging.getLogger("treg").warning("event=route_quality_disabled", exc_info=True)
                quality_reader = None
            routed_call.configure_route_quality_reader(quality_reader)
            if quality_reader is not None:
                from .domain.catalog import store as catalog_store
                quality_reader.warm(catalog_store.load().contracts)
            mcp_reader_bound = role != "control" and _mcp is not None
            if mcp_reader_bound:
                _mcp.configure_endpoint_observation_reader(endpoint_observations)
            fault_handler = analytics.install_fault_handler()
            analytics.capture_service_started(role)
            for problem in turnstile.misconfiguration():
                logging.getLogger("treg").warning("event=turnstile_misconfigured problem=%s", problem)
            traffic_reporting = org_traffic.start_reporting() if role != "control" else False
            sample_task = None
            if role != "control" and (settings := get_settings()).stack_sample_at:
                from .infra import stack_sample
                sample_task = asyncio.create_task(stack_sample.run(
                    settings.stack_sample_at, settings.stack_sample_s, settings.stack_sample_hz))
            stall_watch = None
            try:
                async with _mcp.mcp_lifespan() if mcp_reader_bound else nullcontext():
                    with frozen_startup_heap():
                        stall_watch = start_loop_stall_watch()
                        yield
            finally:
                try:
                    workers = [task for task in (
                        gauge_task, trim_task, memory_task, ads_task, affiliate_task, prune_task, find_task, rate_task,
                        allowance_task, suppression_task, segment_lookup_task, skills_task, sample_task,
                    ) if task is not None]
                    for task in workers:
                        task.cancel()
                    # Wait for session rollback/close before the event loop or shared client closes.
                    # A second cancellation during asyncio.run() teardown can interrupt that cleanup.
                    await asyncio.gather(*workers, return_exceptions=True)
                    if mcp_reader_bound:
                        _mcp.clear_endpoint_observation_reader(endpoint_observations)
                    routed_call.clear_endpoint_observation_reader(endpoint_observations)
                    routed_call.configure_route_quality_reader(None)
                    await arena.shutdown()
                    await endpoint_observations.aclose()
                    # analytics LAST: it is the sink the other two report their losses into, and a
                    # drop during their drain is the one most worth hearing about.
                    for sink in (audit, media, idempotency, call_object_writer, archive, call_events):
                        try:
                            await sink.drain()
                        except Exception as exc:  # noqa: BLE001 - what the others hold must not go with it
                            logging.getLogger("treg").error("drain of %s failed: %s", sink.__name__, type(exc).__name__)
                    if gauge_task is not None:
                        _emit_money_timings()
                    if rate_task is not None:
                        rate_observe.flush()
                    await stop_money_trace(trace_runner)
                    await analytics.drain()
                    await app.state.http.aclose()
                    await app.state.sponsored_forward.aclose()
                    from .infra import provider_rate
                    await provider_rate.drain()
                    await kv.close()
                    from .infra import org_endpoint_quota
                    await org_endpoint_quota.close()
                finally:
                    if traffic_reporting:
                        org_traffic.stop_reporting()
                    try:
                        await stop_loop_stall_watch(stall_watch)
                        await stop_money_trace(trace_runner)
                    finally:
                        analytics.remove_fault_handler(fault_handler)

    return lifespan


def create_app(role: AppRole = "all", *, archive_object_store=None) -> FastAPI:
    """Assemble one role from api.py's route definitions through an explicit factory."""
    if role not in ("all", "dataplane", "control"):
        raise ValueError(f"unknown app role: {role!r}")

    # Deferred to avoid a cycle: api.py defines the router, then calls this factory for api:app.
    from . import api as api_module
    from .application.call import keyslots
    from .domain.catalog import store as catalog_store
    from .domain.governance import access as access_policy

    access_policy.configure_catalog_ids(lambda name: name in catalog_store.load().by_id)
    configure_table_price()
    keyslots.check_accounts()  # an unusable TREG_PLATFORM_ACCOUNTS entry refuses to start
    configure_provider_labels()
    configure_key_usage()
    configure_agent_payments()

    expose_docs = role != "dataplane"
    app = FastAPI(
        title="treg",
        version="0.0.1",
        lifespan=_lifespan(role),
        openapi_url="/openapi.json" if expose_docs else None,
        docs_url="/docs/api" if expose_docs else None,
        redoc_url=None,
    )
    app.state.endpoint_observation_reader = CachedEndpointObservationReader(
        # Background: `CachedEndpointObservationReader` never awaits the source on the request path
        # (a miss returns empty and schedules a refresh task), so these aggregates over `callrecord`
        # are off-request work and belong off the API's pool.
        PostgresEndpointObservationReader(background_session_maker)
    )

    # Registration order is part of the compatibility surface. add_middleware prepends entries.
    if role != "control":
        app.add_middleware(sponsored_forward.SponsoredForwardMiddleware)
    app.add_middleware(_LegacyHostRedirectMiddleware)
    app.add_middleware(_SecurityHeadersMiddleware)
    if role != "dataplane":
        app.add_middleware(AffiliateClickMiddleware)
    app.add_middleware(_ClientNoticeMiddleware)
    app.add_middleware(_BodyDecodeMiddleware)
    app.add_middleware(org_traffic.RequestLogMiddleware)
    app.add_middleware(_AdminPortMiddleware)
    app.add_middleware(request_cpu.RequestCpuMiddleware)
    if get_settings().local_dev:
        app.add_middleware(_DevTitleMiddleware)
    app.add_exception_handler(OverflowError, api_module._id_out_of_range)
    app.add_exception_handler(DBAPIError, api_module._db_id_out_of_range)
    bootstrap_handlers._stamp_call_exit = call_routes._stamp_call_exit
    for busy in DB_BUSY_ERRORS:
        app.add_exception_handler(busy, bootstrap_handlers._pool_saturated)
    for wrapper in DB_BUSY_WRAPPERS:
        app.add_exception_handler(wrapper, bootstrap_handlers._db_error)
    app.add_exception_handler(ReportBusy, bootstrap_handlers._report_busy)
    app.add_exception_handler(OldCallsUnavailable, bootstrap_handlers._old_calls_unavailable)
    app.add_exception_handler(StarletteHTTPException, bootstrap_handlers._mark_treg_own_errors)

    _include_role_routes(app, api_module, role)
    _install_head_and_openapi(app)

    if role != "control" and _mcp is not None:
        # Claude removes the final slash and does not follow redirects. Normalize before any mount.
        app.add_middleware(_mcp.NormalizeMCPPath)
        app.mount("/mcp", _mcp.mcp_app)

    startup_checks = list(ROLE_STARTUP_CHECKS[role])
    if _mcp is None and "treg.mcp.mcp_lifespan" in startup_checks:
        startup_checks.remove("treg.mcp.mcp_lifespan")
    app.state.role = role
    app.state.role_manifest = {
        "routes": _route_manifest(app.routes),
        "background_tasks": list(ROLE_BACKGROUND_TASKS[role]),
        "startup_checks": startup_checks,
    }
    app.state.archive_object_store = archive_object_store
    # Last, so an extension's install sees the finished app. A missing required one refuses to start.
    app.state.extensions = policy.load_extensions(app, get_settings().required_extensions)
    check_sponsored_endpoints()
    return app
