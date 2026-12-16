const test = require('node:test');
const assert = require('node:assert/strict');
const {formatDate, escapeHTML, validateDocument, renderScreenplay} = require('../frontend/studio.js');

test('timestamps use a universal UTC display', () => {
    assert.equal(formatDate('2025-01-01T00:00:00Z'), '2025-01-01 00:00:00 UTC');
    assert.equal(formatDate(null), 'Not recorded');
});

test('untrusted text is escaped for display', () => {
    assert.ok(!escapeHTML('<script>alert(1)</script>').includes('<script>'));
});

test('original author speech survives screenplay rendering', () => {
    const blocks = [
        {id:'a',type:'scene_heading',text:'EXT. COURTYARD - DUSK'},
        {id:'b',type:'dialogue_area',character:'RIVER',purpose:'Invite a volunteer.',
            complete:true,speeches:[{id:'c',character:'RIVER',text:'The gate is open.',parenthetical:''}]}
    ];
    assert.match(renderScreenplay(blocks), /The gate is open\./);
});
