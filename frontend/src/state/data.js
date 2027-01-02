import { storageGet } from './storage.js'
import { createElements } from './context'
import { LS } from './constants.js'
import { FIND_EMPTY } from './find.js'
import { parseToolAccess, unchosenToolAccess } from '../toolAccess'
export default function data(){
    let cfg={active:null,orgs:{}}; try{ cfg=JSON.parse(storageGet(LS))||cfg; }catch(e){}
    return {
      // the tool hub: hub.tools is every version of the team's tools (newest first); hub.tool the
      // opened one; hub.tab overview|versions|price|listing|earnings|runs|health; run the opened run
      hubOn:false, hub:{loading:false, tools:[], tool:null, tab:'overview', earnings:null, health:null, err:'', note:'', confirmRetire:null, runOpen:null},
      run:{loading:false, data:null, err:''},
      elements: createElements(),
      bootReady: false, bootFailed: false,
      bootStartedAt: performance.now(),  // ms since navigation: where the loader's animations already are (App.vue)
      sessionChecked: false,  // /auth/me has answered (a page drawn before boot finishes waits on this for sign-in state)
      theme: storageGet('treg-theme')||'light',
      mobileNav: false,  // mobile sidebar toggle
      // True when this load is a PUBLIC catalog URL (/catalog, /catalog/<slug>). The catalog API is
      // unauthenticated, so the same catalog views render for a signed-out visitor - that is
      // what makes the catalog indexable without maintaining a second copy of the UI. Everything
      // that needs a session (org switcher, vault, activity, team, try-it) is hidden on `authed`.
      publicCatalog:false, oauthSignin:false,
      cfg, tokenInput:'', busy:false, loginErr:'', addOrg:false, orgMenu:false, orgMenuStyle:null,
      emailInput:'', codeInput:'', emailStage:false, devCode:'', resending:false, resendWait:0, resendTimer:0, resendNote:'', pendingInvites:[], invitePrefill:'', inviteChoice:false, inviteBusy:false,
      inviteSel:{}, inviteLinkOrg:null, inviteErr:'',  // multi-select accept: checked ids, the org_id the clicked email link was for, partial-failure note
      tut:{i:0, panel:null}, tutCopied:false, tourI:0, helpMode:null, xtut:{i:0},
      newOrg:false, newOrgName:'', orgBusy:false, orgErr:'', orgMsg:'', memberFunds:false, teamAdmins:null,
      orgMembers:[], orgMembersLoaded:false, orgInvites:[], inviteEmail:'', inviteRole:'member', lastInvite:null,
      editAccess:null, accessMember:null, accessDraft:null, accessBusy:false, inviteAccess:parseToolAccess(null, []), inviteLocalRun:true, accessNote:'',
      // agents (machine identities), projects (sub-scope) and deny rules (policy)
      orgTab:'members', showInvite:false, showAddAgent:false,
      apiKeys:[], apiKeySpend:null, keyName:'', keyNameInvalid:false, keyBusy:false, keyErr:'', keyMsg:null, keyNotices:{}, editKey:null, editKeyName:'', keyMenu:null, keyConfirm:null, activityKey:'',
      agentSnip:'prompt',   // which paste-ready snippet the agent card shows (prompt = hand-to-agent, first)
      snipAgent:null,    // an EXISTING agent whose setup snippets are open (no token — placeholder)
      agents:[], agentName:'', agentRole:'member', agentCap:-1, agentBusy:false, agentErr:'', agentProjSel:{}, agentAccess:unchosenToolAccess([]),
      observedAgents:[], promoteHint:'', promotePending:null,
      orgSequence:0, credentialIssues:{}, confirmAgent:null, // unacknowledged key results, memory only and scoped by org
      projects:[], projectName:'', projBusy:false, confirmProj:null, projDraft:{},
      editProj:null, projToolDraft:{}, projToolBusy:false,
      denyRules:[], denyForm:{host:'',path_prefix:'',method:'',user_id:null,project_id:null,note:''}, denyBusy:false, confirmDeny:null, cliDeny:[],
      bootVersion:'', newVersion:false,
      usage:null, usageErr:'', usageToolPage:0, usageDayPage:0, usageDays:30, usageSpend:null, usageSpendBusy:false, usageSpendErr:'', spendRange:{preset:30, from:'', to:''}, spendFilter:{group:'day', key:'', provider:'', stack:'key'}, spendRankPage:0, spendRankOpen:false, myUsage:null, actTab:'feed', buildTab:'vendor',  // Activity page: 'feed' | 'usage'
      tagUsage:{}, tagUsageErr:{}, tagKeys:[],   // spend per X-Treg-Meta key: {customer:{…}, workspace:{…}}
  // usage-metering: rollups + the member's own used/cap
      // Billing (Stripe top-ups). `billing` null = not loaded / not an admin; billing.configured
      // false = this deployment sells no balance, so the whole block stays hidden.
      billing:null, signupCredit:'', billingNote:'', billingBusy:false, topupAmount:10, autoAmount:10, autoThreshold:5, autoPerHour:5, autoMonthlyCap:'', autoConsent:false, autoOpen:false, autoErr:'',
      topupOpen:false, topupPick:10, topupOther:null, topupAuto:true, topupErr:'',
      capCfg:null, capOrgId:null, capUsd:0, capBusy:false, capErr:'',
      memberCapUsd:'', memberCapBusy:false, memberCapErr:'', memberCapOpen:false,
      archiveBusy:false, archiveErr:'', publicSkillsBusy:false, publicSkillsErr:'',
      renameName:'', renameSlug:'', renameBusy:false, renameErr:'',
      budgets:[], budgetsState:'idle', budDims:[], budSeen:[], budDim:'', budVal:'', budDaily:'', budBusy:false, budErr:'',
      bhist:{items:[],credits:[],loading:false,ok:true,invoicesOk:true,nextCursor:null,error:false},
      bhistFilter:'all', bhistPage:0, bhistCursors:[''], bhistOrgId:null,
      // Referral program. Seeded with the same SHAPE the API returns (terms/totals/cap present and
      // zeroed) so the template can read ref.terms.hold_days on the very first paint. `loaded` keeps
      // the subtitle invisible until the real terms arrive.
      refTab:'friend',  // 'friend' | 'partner' — the fork at the top of the Referrals view
      ref:{loading:false,loaded:false,eligible:false,code:'',link:'',credit_org:null,referrals:[],
           terms:{referrer_micro:0,referred_micro:0,min_topup_micro:0,hold_days:0},
           totals:{signed_up:0,topped_up:0,earned_micro:0,pending_micro:0},cap:{paid:0,limit:0,standard_limit:0,affiliate:false}},
      refCopied:false,
      // The team's end users (state/endUsers.js): open = id -> its connections, once expanded.
      endUsers:{list:[], page:0, cursors:[null], next:null, total:0, loading:false, loaded:false, err:'', open:{}, confirm:null, q:'', provider:'', attention:false},
      confirmDel:'', confirmLeave:false, confirmRemove:null,
      showJoin:false, joinCode:'', joinBusy:false, joinErr:'',
      secrets:[], showSecrets:false, secretRows:[{name:'',value:'',kind:'env'}], secretBusy:false, secretErr:'', runNote:'',
      newTool:false, toolBusy:false, toolErr:'', confirmDelTool:null, confirmDelSecret:null,
      tForm:{id:null, name:'', base_url:'', bindings:[]},
      addToolMenu:false,  // the ＋ Add tool [endpoint | cli] chooser
      // Connections: registry OAuth connects (see oauth_providers.py). `providers` is what treg
      // holds an approved app for; `connections` is what this org has actually connected.
      providers:[], providersSettled:false, connections:[], connErr:'', connBusy:false, confirmDisc:null, resPick:null,
      mkService:null,  // the open provider page
      byokFocus:null,  // provider card to flash after a "Bring your own key" jump to Connections
      connQ:'', connKind:'',  // the provider filter on Connections, and '' | 'account' | 'key'
      // Catalog tab bar: 'all' + one key per catalog category.
      mkTab:'all',
      platLogoBad:{},  // platform slug (or `v:`+vendor) → no /logos/platforms/<slug>.svg (/logos/<vendor>.svg), so draw the initial tile
      // Endpoint catalog (GET /catalog/*): the platform axis of the catalog. Everything here is
      // optional — a server without the catalog routes just renders no platform shelf.
      freeCalls:null,  // {left, limit, unavailable_until?} for the active team (loadFreeCalls)
      platDataTeam:null,  // the team platData's daily_free was asked for (see refreshPlatformOffers)
      platPrefetch:null,  // {slug, request}: see prefetchPlatform
      plats:{list:[], providers:{}, providerCounts:{}, totalEndpoints:0, loaded:false, loading:false, settled:false},  // settled: answered, even if it failed
      // Find tools for a job (state/find.js): phase idle | recall | reading | done | error
      find:{...FIND_EMPTY}, findCopied:'', findSoon:false,
      platSlug:null, platData:null, platErr:'', platLoading:false,
      platSetupOpen:false, // a platform shelf's account-and-setup list has been expanded
      platShelfOpen:{},    // category → its featured shelf has been expanded to the full tile list
      platQ:'',            // the shelf's search box
      epTab:{},            // endpoint id → which pane of its detail is showing ('req' | 'res' | 'rev')
      verdictKinds:['useful','partly','not_useful'],   // an endpoint's agent verdicts, in bar order
      platCap:null,        // the compared capability a platform URL names, by its key (`compare`)
      drawerTool:null,       // endpoint id open in the tool drawer
      epInfo:{},         // endpoint id → {loading, data} from /catalog/endpoints/<id>
      platComparisonLead:null,    // the endpoint whose detail carries the open comparison's siblings and plan
      platComparisonSort:{key:'price', dir:'asc'},   // the comparison's order (DataTable v-model:sort)
      mkTools:null,        // {service, loading, err, data} from /catalog/providers/<service>
      platEx:{},           // endpoint id → {open, loading, err, text} for the lazily-fetched example
      platCopied:'',       // endpoint id whose `treg call` line was just copied
      capAsk:null,  // the access question, asked when a one-method provider has several scope levels
      accountAsk:null,
      methodAsk:null,  // separate grants behind one provider: one selected method, then Continue
      tokenAsk:null,  // bring-your-own-bot setup (Slack): a form, not a redirect
      extraCred:{}, extraBusy:null,  // second credential a provider needs on top of OAuth (Google Ads' developer token)
      cfgMenu:false,  // detail-page ⚙ Configure tool-picker (skills with >1 tool)
      tryMenu:false,  // detail-page ▶ Try it tool-picker (skills with >1 tool)
      // catalog endpoint Try-it drawer
      callView:null, callViewFull:false, callCopied:'',  // Activity → one call's request/response drawer
      actOkOnly:true,  // Activity feed: successes only by default; the toggle shows failed/refused too
      epTry:null, epTryTab:'agent', epTryAccess:null, epTryAccessByMethod:{}, epTryAuthMethod:'', epTryParams:[], epTryBody:'', epTryResp:'', epTryStatus:null,
      epTryRecovery:null, epTryReceipt:{}, epTryConfirm:false,
      epTryMs:null, epTryCost:null, epTryBusy:false, epTryFirst:false, epTryEmpty:false,
      catalogClis:null,  // bin → catalog default deny patterns (lazy, from /providers.json)
      newSkill:false, skillJson:'', skillBusy:false, skillErr:'', skillMode:'folder',
      skillFiles:[], detected:null, skillSel:{}, skillVals:{}, skillResults:null,
      sessionMode:false, activeSlug: storageGet('treg-active')||null, meta:{github:false, public_url:location.origin},
      view:'tools', q:'', err:'', loading:false, toolTab:'all', bundles:[], confirmDelBundle:null, installCopied:null,
      copyRecipe:null, recipeTab:'CLI', viewRecipe:null, recipeSaved:false,
      // detail pages (shareable /app/skills/<name> + /app/tools/<name> deep links)
      detail:null, detailData:null, detailErr:'', detailLoading:false, detailFile:'SKILL.md', detailCopied:'', detailNote:'',
      shareGate:null,  // logged-out arrival at a shared detail link: {kind,name} → focused sign-in page (no tour)
      share:{on:false, email:'', role:'viewer', full:true, busy:false, err:'', sent:null, member:null},  // detail-page "Share…" (invite + land on this page)
      me:'', icHash:'', myOrgs:[],
      reviewOffers:true,  // /auth/me: whether agents may offer to post a review for you
      meAvatar:null, uploadsOn:false, avatarDialog:false,  // /auth/me: your avatar, whether this registry takes uploads; the Your avatar dialog
      onboarded:true,  // first-run onboarding done (server flag; gates autoTeam)
      welcome:{on:false, step:1, agent:'claude-code', replay:false, campaignMicro:0},  // first-run modal: pick your agent → setup line → try it; agent is also what Getting started shows
      firstTeam:{busy:false, name:'', err:''},  // first-run: the team the server made (named on Getting started) or why it could not
      emptyTab:'agent',
      tools:[], health:{}, calls:[], runs:[], callsLoaded:false, activityNext:null, activityOldNote:'', activityOlderBusy:false,
      proxy: location.origin, copyTool:null, snippetTab:'cURL', snippetTabs:['cURL','CLI','Claude Code','Python','Node'], copied:false,
      exPath:'<PATH>', exMethod:'GET',
      tryTool:null, tryMethod:'GET', tryPath:'', tryBody:'', trying:false, tryResp:null, tryStatus:0, tryMs:0,
      useMode:'call',
      startCopyError:'', startCopied:'', startTab:'access', startAgentOpen:false, startTokenShow:false, startProgress:null, startWatching:false, firstCallBusy:false, firstCallErr:'', mdMenu:false, llmsCopied:false, myToken:null, _myTokenOrg:null, defaultKeyId:null, defaultKeyState:null, tokenCopied:false,
      agentGuide:null, agentGuideCopied:false, agentRowCopied:null,
      reqAsk:false, reqDone:false, reqBusy:false, reqErr:'', reqForm:{capability:'', note:'', contact:''},
      demo:{signin:false},
    teamResources:[],
teamResourceBusy:false,
teamResourceErr:'',
teamResourceProvider:'',
teamResourceKind:'',
teamResourcePage:1,
teamResourcePageSize:10,
teamResourceCopied:null,
teamResourceStatus:{},
teamResourceShowEnded:false,
teamResourceNow:Date.now(),
sandboxDialog:null,
epTryBodyType:'json',
epTryMultipart:[],
epTryFiles:{},
epTryAudioUrl:'',
epTryAudioName:'speech.mp3',
fishVoices:[],
fishVoicesSource:'platform',
fishVoiceBusy:false,
fishVoiceNote:'',
fishVoiceDialog:null,
};
  }
