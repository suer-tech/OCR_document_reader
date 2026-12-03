"""Browser regression checks for the local atlas. No OCR services or document inputs."""
from pathlib import Path

from playwright.sync_api import sync_playwright


def main():
    page_file=Path(__file__).resolve().parents[2]/"docs/wiki/DOCUMENT_PROCESSING_SCENARIOS.html"
    with sync_playwright() as pw:
        browser=pw.chromium.launch(channel="chrome",headless=True)
        page=browser.new_page(viewport={"width":1360,"height":840})
        errors=[]
        page.on("pageerror",lambda e: errors.append(str(e)))
        page.goto(page_file.as_uri())
        page.wait_for_selector("#routeViewport svg")
        result=page.evaluate("""()=>{
          let variants=0,steps=0;
          for(const g of data.diagrams){
            showDiagram(g.id);
            if(document.querySelectorAll('#routeViewport g.node').length!==Object.keys(g.nodes).length)throw Error(g.id);
            for(const [i,[a]] of g.edges.entries()){
              if(!document.getElementById('arc-'+i))throw Error('Missing arrow '+g.id+':'+i);
              const p=pathTo(entries,(n,s)=>n===a&&afterEdge(i,s)!==null);
              if(!p)throw Error('Unreachable '+g.id+':'+i);
              let state=initialContext(),node=p.entry;
              for(const j of [...p.path,i]){
                if(g.edges[j][0]!==node||!(state=afterEdge(j,state)))throw Error('Invalid path '+g.id);
                node=g.edges[j][1];steps++;
              }
              variants++;
            }
          }
          for(const p of data.profiles){
            const g=routeIndex.get('journey-'+p.id);
            if(!g||!Object.keys(g.nodes).some(n=>n.startsWith('p_')))throw Error('Missing journey '+p.id);
            const plan=routeIndex.get('plan-'+p.id);
            if(p.steps.length&&JSON.stringify(Object.values(plan.nodes).map(n=>n.label))!==JSON.stringify(p.steps))throw Error('YAML order '+p.id);
          }
          showDiagram('overview');return {profiles:data.profiles.length,variants,steps};
        }""")
        page.select_option("#profilePick","passport_registration")
        page.wait_for_function("simulation.id==='journey-passport_registration'")
        page.select_option("#scenarioPick",label="Исчерпаны повторы воркера")
        page.clock.install()
        page.click("#playRoute")
        page.click("#pauseRoute")
        assert page.evaluate("runState==='paused'")
        page.click("#pauseRoute")
        for _ in range(220):
            if page.evaluate("runState==='choice'||runState==='done'"):
                break
            page.clock.run_for(1101)
        assert page.evaluate("""()=>{
          const edges=trail.map(i=>simulation.edges[i]);
          const retries=edges.flatMap(([a,b],i)=>a==='budget'&&b==='retryPublish'?[i]:[]);
          return retries.length===simulation.limits.worker&&retries.every(i=>
            edges[i+1][1]==='oldAck'&&edges[i+2][1]==='worker');
        }""")
        page.select_option("#scenarioPick",label="Остановка после публикации повтора до ACK")
        page.click("#playRoute")
        for _ in range(90):
            if page.evaluate("runState==='done'"):
                break
            page.clock.run_for(1101)
        assert page.evaluate("here==='retryWindow'&&trail.every(i=>simulation.edges[i][1]!=='oldAck')")
        page.select_option("#scenarioPick","build:entry")
        page.locator("#playChoices button").filter(has_text="multipart").click()
        page.locator("#playChoices button").first.click()
        page.locator("#playChoices button").filter(has_text="Отменить шаг").click()
        page.click("#playRoute")
        page.clock.run_for(2400)
        assert page.evaluate("here==='upload'&&runState==='done'&&trail.length===1")
        page.click("#playHistory summary")
        page.click("#replayRoute")
        page.clock.run_for(2400)
        assert page.evaluate("here==='upload'&&runState==='done'")
        page.goto(page_file.as_uri()+"#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fworkers%2Fpipeline_worker.py")
        page.wait_for_function("typeof codeData!=='undefined'&&codeData&&simulation.bytecode")
        assert "workers/pipeline_worker.py" in page.locator("#codeStatus").inner_text()
        nested=page.evaluate("""()=>{
          const id=Object.keys(simulation.nodes).find(id=>simulation.nodes[id].call&&simulation.nodes[id].source.includes('_set_retrying'));
          if(!id)throw Error('Direct helper missing');
          expandCall(id);
          const enter=outgoing.get(id).find(i=>simulation.edges[i][3].startsWith('войти'));
          const ret=outgoing.get(id).map(i=>simulation.edges[i]).find(e=>e[3]==='далее')[1];
          const sub=simulation.edges[enter][1];
          if(!pathTo([sub],n=>n===ret,([,,kind])=>kind!=='error'))throw Error('Missing return to caller');
          return simulation.nodes[sub].name;
        }""")
        page.select_option("#codeScope","all")
        assert page.locator("#codeFile option").count()==page.evaluate("codeData.modules.length")
        page.locator("#codeSearch").fill("no_module_with_this_name_123")
        assert page.locator("#codeStatus").inner_text()=="Совпадений нет"
        page.locator("#codeSearch").fill("run_processor")
        if page.evaluate("!!data.recordings"):
            page.click("#examplesToggle")
            page.wait_for_function("simulation.recording===true")
            assert page.locator("#examplePick option").count()==page.evaluate("Object.keys(recordingData.cases).length")
            page.locator("#exampleQuery").fill("worker_routes_passport_input")
            assert page.locator("#examplePick option").count()>0
            page.select_option("#exampleScale","line")
            page.locator("#examplePos").press("Home")
            for _ in range(3):
                page.locator("#examplePos").press("ArrowRight")
            page.click("#playRoute")
            page.clock.run_for(1150)
            assert page.evaluate("here==='4'&&document.getElementById('examplePos').value==='4'")
            page.click("#pauseRoute")
        page.set_viewport_size({"width":390,"height":844})
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors,errors
        print(result,nested)
        browser.close()


if __name__=="__main__":
    main()
