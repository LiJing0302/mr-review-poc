import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import singleReviewBounds, {validatePath} from '../extensions/single-review-bounds.js';

test('read and search paths stay within the fixed snapshot', () => {
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'single-review-'));
  try {
    const root=path.join(dir,'repo');fs.mkdirSync(root);fs.writeFileSync(path.join(root,'file.ts'),'x');fs.writeFileSync(path.join(dir,'outside'),'x');fs.symlinkSync(path.join(dir,'outside'),path.join(root,'link'));
    assert.equal(validatePath(root,'file.ts'),true);
    assert.equal(validatePath(root,'.'),true);
    assert.equal(validatePath(root,'../outside'),false);
    assert.equal(validatePath(root,'link'),false);
    assert.equal(validatePath(root,'missing'),false);
    let handler;singleReviewBounds({on:(_event,fn)=>{handler=fn}});process.env.MR_REVIEW_HEAD_WORKTREE=root;
    assert.equal(handler({toolName:'read',input:{path:'file.ts'}}),undefined);
    assert.equal(handler({toolName:'bash',input:{command:'pwd'}}).block,true);
    assert.equal(handler({toolName:'grep',input:{path:'..'}}).block,true);
    fs.mkdirSync(path.join(root,'nested'));
    assert.equal(handler({toolName:'codegraph_explore',input:{}}),undefined);
    assert.equal(handler({toolName:'codegraph_explore',input:{projectPath:root}}),undefined);
    assert.equal(handler({toolName:'codegraph_explore',input:{projectPath:'nested'}}).block,true);
    assert.equal(handler({toolName:'codegraph_explore',input:{projectPath:'..'}}).block,true);
    assert.equal(handler({toolName:'mcp__mr_cbm__search_graph',input:{}}).block,true);
    process.env.MR_CBM_PROJECT='snapshot';
    assert.equal(handler({toolName:'mcp__mr_cbm__search_graph',input:{project:'snapshot'}}),undefined);
    assert.equal(handler({toolName:'mcp__mr_cbm__search_graph',input:{project:'other'}}).block,true);
  } finally { fs.rmSync(dir,{recursive:true,force:true});delete process.env.MR_REVIEW_HEAD_WORKTREE;delete process.env.MR_CBM_PROJECT; }
});
