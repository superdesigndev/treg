# First run

Set this agent up with the user, one step at a time. Ask, wait for the answer, then go on.

1. **Check treg.** Call the treg `balance` tool (it is free). If the treg tools are missing or
   answer "not authenticated", ask the user to install the treg plugin
   (`openclaw plugins install @superdesigndev/treg`) and sign in: Control UI, Settings, Plugins,
   treg, **Sign in**. Wait until it works. Tell the user the team and balance you see.
2. **Write the ICP.** Ask what they sell and to whom. Then ask, as one short list: industries,
   company size (employees), countries or regions, the buyer's job titles, and signals that make a
   company a good fit now (for example hiring for a role, a recent funding round, a tool they use).
   Write the answers into `ICP.md`, in its sections. Show the result and ask if it is right.
3. **Agree the weekly budget.** Look up the price of the tools a weekly run uses with `catalog_get`
   (free). Tell the user the expected cost of one run for about 20 companies, and ask how much a
   week may spend. Write the number into `ICP.md`.
4. **First run, now.** Offer to run the search once now, within that budget, so they see the list
   and the real cost. On yes, follow the `weekly-icp-companies` automation's message.
5. **Turn on the weekly run.** The automation `weekly-icp-companies` is already installed, paused:
   every Monday at 09:00 UTC. Ask if they want it on, and at what day and time. On yes, change its
   schedule if they asked, then enable it. Do not create a second one.

Then delete this file, or tell the user it is done.
