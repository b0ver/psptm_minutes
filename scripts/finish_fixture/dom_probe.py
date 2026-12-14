"""Known-empty evidence contract on offline Chromium DOM fixtures."""
import asyncio
import json
import os
from pathlib import Path
from playwright.async_api import async_playwright


async def main():
    cases=[]
    async with async_playwright() as p:
        browser=await p.chromium.launch(executable_path=os.environ['CHROMIUM_EXECUTABLE_PATH'],
            env={**os.environ,'XDG_CONFIG_HOME':'/tmp/probe-config','XDG_CACHE_HOME':'/tmp/probe-cache'})
        try:
            for mode in ('alone','return','unknown','zero','hidden','disabled','duplicate','chat',
                         'bad_label','offline','event_loop_gap','unarmed','human','no_leave','short_return'):
                page=await browser.new_page()
                await page.set_content('<button id="leave" aria-label="Выйти из встречи">Выйти</button>'
                                       '<button id="people" aria-label="Участники">Участники 1</button>')
                await page.evaluate("window.clock=0; performance.now=()=>window.clock; Object.defineProperty(navigator,'onLine',{value:true,configurable:true})")
                await page.evaluate(Path('/agent/known_empty.js').read_text())
                if mode!='unarmed':await page.evaluate('window.__agentArmOccupancy()')
                result=await page.evaluate('''mode=>{
                  function advance(n){let result;for(let i=0;i<n;i++){window.clock+=1000;result=window.__agentSampleOccupancy()}return result}
                  advance(119);
                  if(mode==='return'||mode==='short_return')people.textContent='Участники 2';
                  if(mode==='unknown')people.textContent='Участники …';
                  if(mode==='zero')people.textContent='Участники 0';
                  if(mode==='human')people.textContent='Участники 2';
                  if(mode==='bad_label')people.textContent='Участники 1 из 2';
                  if(mode==='hidden')leave.hidden=true;
                  if(mode==='disabled')people.disabled=true;
                  if(mode==='no_leave')leave.remove();
                  if(mode==='offline')Object.defineProperty(navigator,'onLine',{value:false});
                  if(mode==='duplicate')document.body.append(people.cloneNode(true));
                  if(mode==='chat'){let chat=document.createElement('div');chat.setAttribute('role','log');document.body.append(chat);chat.append(people)}
                  if(mode==='event_loop_gap')window.clock+=10000;
                  return advance(1);
                }''',mode)
                if mode=='alone':assert result=={'version':1,'status':'only_bot','seconds':120},result
                elif mode=='event_loop_gap':assert result['seconds']==0
                else:assert result['status']!='only_bot' and result['seconds']==0,(mode,result)
                if mode in {'return','unknown','short_return'}:
                    # Browser observes the return even if Python did not poll it.
                    await page.evaluate("people.textContent='Участники 1';window.__agentSampleOccupancy()")
                    result=await page.evaluate('''()=>{let r;for(let i=0;i<119;i++){clock+=1000;r=window.__agentSampleOccupancy()}return r}''')
                    assert result['seconds']==119
                    result=await page.evaluate('clock+=1000;window.__agentSampleOccupancy()')
                    assert result['seconds']==120
                cases.append(mode)
                await page.close()
        finally:await browser.close()
    print(json.dumps({'status':'passed','scope':'synthetic_dom','cases':cases}))


asyncio.run(main())
