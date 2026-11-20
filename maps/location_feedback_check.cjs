const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '..', 'static', 'maps', 'panel.js'), 'utf8');
const start = source.indexOf('  function enableLiveLocation(');
const fn = source.slice(start, source.indexOf('\n  function reasonOf(', start));
function element() {
  return {hidden: true, textContent: '', handlers: {}, addEventListener(name, fn) {this.handlers[name]=fn},
    click() {this.handlers.click()}, setAttribute() {}};
}
function fixture(immediate) {
  const button=element(), recenter=element(), status=element(), fit=element();
  const elements={'[data-map-location]':button,'[data-map-recenter]':recenter,'[data-map-location-status]':status,'[data-map-fit]':fit};
  const callbacks=[], cleared=[], markers=[];
  const panel={querySelector: name=>elements[name]};
  const map={on(){},setCenter(){}};
  const globals={document:{createElement:element}, liveMapCoordinates:(x,y)=>[x,y], window:{
    isSecureContext:true, addEventListener(){}, navigator:{geolocation:{
      watchPosition(ok,fail){callbacks.push({ok,fail}); if(immediate) immediate(ok,fail); return callbacks.length;},
      clearWatch(id){cleared.push(id)}
    }}, AMap:{Marker:class {
      constructor(args){this.position=args.position;markers.push(this)}
      setMap(){} setPosition(p){this.position=p} getPosition(){return this.position}
    }}
  }};
  vm.runInNewContext(fn+'\nenableLiveLocation(panel,map);',{...globals,panel,map,AbortController,state:{api:globals.window.AMap}});
  return {button,recenter,status,callbacks,cleared,markers};
}
for (const code of [1,2,3]) {
  for (const synchronous of [true,false]) {
    const f=fixture(synchronous ? (ok,fail)=>fail({code}) : null);
    f.button.click();
    if(!synchronous) f.callbacks[0].fail({code});
    assert.equal(f.button.textContent,'显示我的位置',`error ${code}, synchronous=${synchronous}: retry must be available`);
    assert.match(f.status.textContent,code===1?/权限/:code===3?/超时/:/不可用|无法/);
    assert.ok(f.cleared.includes(1),'failed watch must be cleared');
  }
}
for (const synchronous of [true,false]) {
  const position={coords:{longitude:113,latitude:28}};
  const f=fixture(synchronous ? ok=>ok(position) : null);
  f.button.click();
  if(!synchronous) f.callbacks[0].ok(position);
  assert.equal(f.markers.length,1);
  assert.match(f.status.textContent,/位置已更新/);
  f.button.click();
  f.callbacks[0].ok(position);
  assert.equal(f.markers.length,1,'stopped watch callback must not create a new marker');
}
console.log(JSON.stringify({passed:true,cases:8,provider:'simulated geolocation callbacks; real panel.js function'}));
