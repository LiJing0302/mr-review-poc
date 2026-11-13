// ts_ast.js — parse TypeScript files with the typescript compiler API and
// print a JSON symbol table. Used by review4/modules/ast_changes.py.
//
// Usage:
//   NODE_PATH=<dir-with-typescript> node ts_ast.js <file> [<file> ...]
//
// Output (stdout, always JSON):
//   {"files": [{"file": "<path as given>",
//                "symbols": [{"name","kind","line","end_line","exported","parent"}]},
//              {"file": "<path>", "error": "<message>"}]}
//
// Symbol kinds: function | method | class | interface | type | enum | variable.
// `line`/`end_line` are 1-based. `exported` is true when the declaration has
// an `export` modifier (for variables: the enclosing VariableStatement).
// `parent` is the enclosing class name for methods, otherwise null.
// Files that cannot be read or parsed produce an "error" entry instead of
// symbols; the script never fails the whole run for one bad file.
"use strict";

const fs = require("fs");

let ts;
try {
  ts = require("typescript");
} catch (e) {
  process.stderr.write("ts_ast.js: cannot require('typescript'): " + e.message + "\n");
  process.exit(2);
}

function isExported(node) {
  const mods = ts.getModifiers ? ts.getModifiers(node) : node.modifiers;
  return !!mods && mods.some((m) => m.kind === ts.SyntaxKind.ExportKeyword);
}

function collectSymbols(file, content) {
  const sf = ts.createSourceFile(file, content, ts.ScriptTarget.Latest, true);
  const symbols = [];

  function add(name, kind, node, parent, exportedOverride) {
    const start = sf.getLineAndCharacterOfPosition(node.getStart(sf));
    const end = sf.getLineAndCharacterOfPosition(node.getEnd());
    symbols.push({
      name,
      kind,
      line: start.line + 1,
      end_line: end.line + 1,
      exported: exportedOverride !== undefined ? exportedOverride : isExported(node),
      parent: parent || null,
    });
  }

  function visit(node) {
    if (ts.isFunctionDeclaration(node) && node.name) {
      add(node.name.text, "function", node);
    } else if (ts.isClassDeclaration(node)) {
      if (node.name) {
        add(node.name.text, "class", node);
      }
      node.members.forEach((m) => {
        if (ts.isMethodDeclaration(m) && m.name && ts.isIdentifier(m.name)) {
          add(m.name.text, "method", m, node.name ? node.name.text : null, false);
        }
      });
    } else if (ts.isInterfaceDeclaration(node)) {
      add(node.name.text, "interface", node);
    } else if (ts.isTypeAliasDeclaration(node)) {
      add(node.name.text, "type", node);
    } else if (ts.isEnumDeclaration(node)) {
      add(node.name.text, "enum", node);
    } else if (ts.isVariableStatement(node)) {
      const exported = isExported(node);
      node.declarationList.declarations.forEach((d) => {
        if (ts.isIdentifier(d.name)) {
          add(d.name.text, "variable", d, null, exported);
        }
      });
    }
    ts.forEachChild(node, visit);
  }

  visit(sf);
  return symbols;
}

function main() {
  const files = process.argv.slice(2);
  const out = { files: [] };
  for (const file of files) {
    try {
      const content = fs.readFileSync(file, "utf-8");
      out.files.push({ file, symbols: collectSymbols(file, content) });
    } catch (e) {
      out.files.push({ file, error: String((e && e.message) || e) });
    }
  }
  process.stdout.write(JSON.stringify(out));
}

main();
