// ts_ast.js — parse TypeScript files with the typescript compiler API and
// print a JSON symbol table. Used by review4/modules/ast_changes.py
// (symbols), import_cycles.py (imports) and locals.py (per-function
// locals, attached to function/method/variable symbols).
//
// Usage:
//   NODE_PATH=<dir-with-typescript> node ts_ast.js <file> [<file> ...]
//
// Output (stdout, always JSON):
//   {"files": [{"file": "<path as given>",
//                "symbols": [{"name","kind","line","end_line","exported","parent",
//                             "locals": [{"name","kind","line",
//                                         "uses": [{"line","nested"}]}]}],
//                "imports": [{"module","line","kind","type_only","resolved"}],
//                "strings": [{"kind","text","line","attr"}]},
//              {"file": "<path>", "error": "<message>"}]}
//
// Symbol kinds: function | method | class | interface | type | enum | variable.
// `line`/`end_line` are 1-based. `exported` is true when the declaration has
// an `export` modifier (for variables: the enclosing VariableStatement).
// `parent` is the enclosing class name for methods, otherwise null.
// `locals` is present only on function/method symbols and on variable
// symbols whose initializer is an arrow/function expression. A local is a
// parameter, a variable declared in the function body (outside nested
// functions), or a catch variable; each `use` is a reference resolving to
// that local, with `nested: true` when the reference sits inside a nested
// function-like node (callback, effect, timer, ...). Shadowing by nested
// scopes is honoured; block-scoped let/const inside a nested function are
// conservatively treated as shadowing the whole nested function.
// `imports` lists static imports, re-exports, require() and dynamic
// import() with a string-literal specifier. `resolved` is the absolute
// path for relative specifiers that exist on disk, else null; bare package
// specifiers are never resolved. `type_only` marks `import type` /
// `export type` (erased at compile time: no runtime cycle).
// `strings` lists user-visible strings for the i18n module: JSX child
// text, JSX attribute string literals (except testID), and string
// literals inside JSX expression containers. Whitespace-only text,
// single characters, digits-only strings and paths/URLs are excluded.
// Files that cannot be read or parsed produce an "error" entry instead of
// symbols; the script never fails the whole run for one bad file.
"use strict";

const fs = require("fs");
const path = require("path");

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

function isFunctionLike(node) {
  return ts.isFunctionDeclaration(node) || ts.isFunctionExpression(node) ||
    ts.isArrowFunction(node) || ts.isMethodDeclaration(node) ||
    ts.isConstructorDeclaration(node) || ts.isGetAccessorDeclaration(node) ||
    ts.isSetAccessorDeclaration(node);
}

function collectBindingNames(nameNode, out) {
  if (ts.isIdentifier(nameNode)) {
    out.push(nameNode.text);
  } else if (ts.isObjectBindingPattern(nameNode) || ts.isArrayBindingPattern(nameNode)) {
    for (const el of nameNode.elements) {
      if (ts.isBindingElement(el)) {
        collectBindingNames(el.name, out);
      }
    }
  }
}

// Declarations directly in `node`'s scope (not inside nested functions or
// classes): `var` declarations anywhere in the body (they hoist to function
// scope) plus `let`/`const`/catch declarations at the top level of the body
// block. `let`/`const` inside nested blocks are NOT collected: they shadow
// only their block, so a reference outside that block still resolves to the
// outer local (a reference inside the block is conservatively attributed to
// the outer local — a known, rare over-approximation).
function ownDeclarationNames(node) {
  const names = [];
  function walk(n, topLevel) {
    if (n !== node && (isFunctionLike(n) || ts.isClassDeclaration(n))) return;
    if (ts.isVariableDeclaration(n)) {
      const list = n.parent;
      const isVar = list && (list.flags & ts.NodeFlags.Var) !== 0;
      if (isVar || topLevel) collectBindingNames(n.name, names);
    } else if (ts.isCatchClause(n) && n.variableDeclaration) {
      if (topLevel) collectBindingNames(n.variableDeclaration.name, names);
    }
    const childTop = topLevel && (ts.isVariableStatement(n) ||
      ts.isVariableDeclarationList(n) || ts.isVariableDeclaration(n));
    ts.forEachChild(n, (c) => walk(c, childTop));
  }
  const body = node.body;
  if (body && ts.isBlock(body)) {
    for (const st of body.statements) walk(st, true);
  }
  return names;
}

function isReference(node, parent) {
  if (!parent) return true;
  if (ts.isPropertyAccessExpression(parent) && parent.name === node) return false;
  if (ts.isPropertyAssignment(parent) && parent.name === node) return false;
  if (ts.isPropertySignature(parent) && parent.name === node) return false;
  if (ts.isMethodSignature(parent) && parent.name === node) return false;
  if (ts.isVariableDeclaration(parent) && parent.name === node) return false;
  if (ts.isFunctionDeclaration(parent) && parent.name === node) return false;
  if (ts.isFunctionExpression(parent) && parent.name === node) return false;
  if (ts.isMethodDeclaration(parent) && parent.name === node) return false;
  if (ts.isClassDeclaration(parent) && parent.name === node) return false;
  if (ts.isBindingElement(parent) &&
      (parent.name === node || parent.propertyName === node)) return false;
  if (ts.isParameter(parent) && parent.name === node) return false;
  if (ts.isCatchClause(parent) && parent.variableDeclaration &&
      parent.variableDeclaration.name === node) return false;
  if ((ts.isBreakStatement(parent) || ts.isContinueStatement(parent)) &&
      parent.label === node) return false;
  if (ts.isLabeledStatement(parent) && parent.label === node) return false;
  if (ts.isImportSpecifier(parent) || ts.isExportSpecifier(parent)) return false;
  if (ts.isImportClause(parent) && parent.name === node) return false;
  if (ts.isJsxOpeningElement(parent) || ts.isJsxClosingElement(parent)) return false;
  if (ts.isJsxSelfClosingElement(parent)) return false;
  return true;
}

// Locals of one function-like node: params + direct declarations, with the
// references that resolve to them. `nested` marks references inside a
// nested function-like node.
function analyzeLocals(funcNode, sf) {
  const locals = new Map();
  function declare(name, kind, anchorNode) {
    if (locals.has(name)) return;
    const pos = sf.getLineAndCharacterOfPosition(anchorNode.getStart(sf));
    locals.set(name, { name, kind, line: pos.line + 1, uses: [] });
  }
  if (funcNode.parameters) {
    for (const p of funcNode.parameters) {
      const names = [];
      collectBindingNames(p.name, names);
      for (const n of names) declare(n, "param", p.name);
    }
  }
  const scopes = []; // shadow sets of nested functions, innermost last
  let depth = 0;
  function visit(node, parent) {
    if (node === funcNode) {
      ts.forEachChild(node, (c) => visit(c, node));
      return;
    }
    if (ts.isTypeNode(node)) return;
    if (isFunctionLike(node)) {
      const shadow = new Set(ownDeclarationNames(node));
      if (node.parameters) {
        for (const p of node.parameters) {
          const names = [];
          collectBindingNames(p.name, names);
          for (const n of names) shadow.add(n);
        }
      }
      scopes.push(shadow);
      depth++;
      ts.forEachChild(node, (c) => visit(c, node));
      scopes.pop();
      depth--;
      return;
    }
    if (ts.isClassDeclaration(node)) {
      depth++;
      ts.forEachChild(node, (c) => visit(c, node));
      depth--;
      return;
    }
    if (ts.isVariableDeclaration(node)) {
      if (depth === 0) {
        const names = [];
        collectBindingNames(node.name, names);
        for (const n of names) declare(n, "variable", node.name);
      }
      ts.forEachChild(node, (c) => visit(c, node));
      return;
    }
    if (ts.isCatchClause(node) && node.variableDeclaration) {
      if (depth === 0) {
        const names = [];
        collectBindingNames(node.variableDeclaration.name, names);
        for (const n of names) {
          declare(n, "catch", node.variableDeclaration.name);
        }
      }
      ts.forEachChild(node, (c) => visit(c, node));
      return;
    }
    if (ts.isIdentifier(node)) {
      if (isReference(node, parent) && locals.has(node.text)) {
        for (let i = scopes.length - 1; i >= 0; i--) {
          if (scopes[i].has(node.text)) return; // resolves to a nested scope
        }
        const pos = sf.getLineAndCharacterOfPosition(node.getStart(sf));
        locals.get(node.text).uses.push({ line: pos.line + 1, nested: depth > 0 });
      }
      return;
    }
    ts.forEachChild(node, (c) => visit(c, node));
  }
  visit(funcNode, null);
  return [...locals.values()];
}

function resolveImport(fromFile, spec) {
  if (!spec.startsWith(".")) return null;
  const base = path.dirname(fromFile);
  const candidates = [
    path.resolve(base, spec),
    path.resolve(base, spec + ".ts"),
    path.resolve(base, spec + ".tsx"),
    path.resolve(base, spec + ".js"),
    path.resolve(base, spec + ".jsx"),
    path.resolve(base, spec, "index.ts"),
    path.resolve(base, spec, "index.tsx"),
    path.resolve(base, spec, "index.js"),
    path.resolve(base, spec, "index.jsx"),
  ];
  for (const c of candidates) {
    try {
      if (fs.existsSync(c) && fs.statSync(c).isFile()) return c;
    } catch (e) {
      // ignore unreadable candidates
    }
  }
  return null;
}

function collectImports(file, sf) {
  const imports = [];
  function lineOf(node) {
    return sf.getLineAndCharacterOfPosition(node.getStart(sf)).line + 1;
  }
  for (const st of sf.statements) {
    if (ts.isImportDeclaration(st) && ts.isStringLiteral(st.moduleSpecifier)) {
      imports.push({
        module: st.moduleSpecifier.text,
        line: lineOf(st),
        kind: "import",
        type_only: !!st.importClause && !!st.importClause.isTypeOnly,
        resolved: resolveImport(file, st.moduleSpecifier.text),
      });
    } else if (ts.isExportDeclaration(st) && st.moduleSpecifier &&
               ts.isStringLiteral(st.moduleSpecifier)) {
      imports.push({
        module: st.moduleSpecifier.text,
        line: lineOf(st),
        kind: "export-from",
        type_only: !!st.isTypeOnly,
        resolved: resolveImport(file, st.moduleSpecifier.text),
      });
    }
  }
  function walk(node) {
    if (ts.isCallExpression(node)) {
      if (node.expression.kind === ts.SyntaxKind.ImportKeyword &&
          node.arguments.length === 1 && ts.isStringLiteral(node.arguments[0])) {
        imports.push({
          module: node.arguments[0].text,
          line: lineOf(node),
          kind: "dynamic-import",
          type_only: false,
          resolved: resolveImport(file, node.arguments[0].text),
        });
      } else if (ts.isIdentifier(node.expression) &&
                 node.expression.text === "require" &&
                 node.arguments.length === 1 &&
                 ts.isStringLiteral(node.arguments[0])) {
        imports.push({
          module: node.arguments[0].text,
          line: lineOf(node),
          kind: "require",
          type_only: false,
          resolved: resolveImport(file, node.arguments[0].text),
        });
      }
    }
    ts.forEachChild(node, walk);
  }
  walk(sf);
  return imports;
}

function collectStrings(file, sf) {
  // User-visible strings for the i18n module: JSX child text, JSX
  // attribute string literals, and string literals inside JSX expression
  // containers (<Text>{"Submit"}</Text>). Whitespace-only text, single
  // characters, digits-only strings and paths/URLs are not UI text.
  // testID attributes are skipped (identifiers, not user-visible text).
  const strings = [];
  const seen = new Set();
  function lineOf(node) {
    return sf.getLineAndCharacterOfPosition(node.getStart(sf)).line + 1;
  }
  function isUiText(text) {
    const t = text.trim();
    return t.length >= 2 && /[A-Za-z\u4e00-\u9fff]/.test(t) &&
      !/^\//.test(t) && !/:\/\//.test(t);
  }
  function push(kind, text, line, attr) {
    const key = kind + "|" + text + "|" + line + "|" + (attr || "");
    if (seen.has(key)) return;
    seen.add(key);
    const entry = { kind, text: text.slice(0, 120), line };
    if (attr) entry.attr = attr;
    strings.push(entry);
  }
  function walk(node) {
    if (ts.isJsxText(node)) {
      const text = node.text.trim();
      if (isUiText(text)) push("jsx_text", text, lineOf(node));
    } else if (ts.isJsxAttribute(node)) {
      const init = node.initializer;
      const name = node.name.getText(sf);
      if (init && ts.isStringLiteral(init) && name !== "testID" &&
          isUiText(init.text)) {
        push("jsx_attribute", init.text, lineOf(node), name);
      }
    } else if (ts.isStringLiteral(node)) {
      const parent = node.parent;
      if (parent && ts.isJsxExpression(parent)) {
        const grand = parent.parent;
        if (grand && (ts.isJsxElement(grand) || ts.isJsxFragment(grand))) {
          if (isUiText(node.text)) {
            push("jsx_expression_string", node.text, lineOf(node));
          }
        }
      }
    }
    ts.forEachChild(node, walk);
  }
  walk(sf);
  return strings;
}

function collectSymbols(file, content) {
  const sf = ts.createSourceFile(file, content, ts.ScriptTarget.Latest, true);
  const symbols = [];

  function add(name, kind, node, parent, exportedOverride, locals) {
    const start = sf.getLineAndCharacterOfPosition(node.getStart(sf));
    const end = sf.getLineAndCharacterOfPosition(node.getEnd());
    const entry = {
      name,
      kind,
      line: start.line + 1,
      end_line: end.line + 1,
      exported: exportedOverride !== undefined ? exportedOverride : isExported(node),
      parent: parent || null,
    };
    if (locals !== undefined) entry.locals = locals;
    symbols.push(entry);
  }

  function visit(node) {
    if (ts.isFunctionDeclaration(node) && node.name) {
      add(node.name.text, "function", node, null, undefined,
          analyzeLocals(node, sf));
    } else if (ts.isClassDeclaration(node)) {
      if (node.name) {
        add(node.name.text, "class", node);
      }
      node.members.forEach((m) => {
        if (ts.isMethodDeclaration(m) && m.name && ts.isIdentifier(m.name)) {
          add(m.name.text, "method", m, node.name ? node.name.text : null, false,
              analyzeLocals(m, sf));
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
          let locals;
          if (d.initializer && (ts.isArrowFunction(d.initializer) ||
                                 ts.isFunctionExpression(d.initializer))) {
            locals = analyzeLocals(d.initializer, sf);
          }
          add(d.name.text, "variable", d, null, exported, locals);
        }
      });
    }
    ts.forEachChild(node, visit);
  }

  visit(sf);
  return { symbols, imports: collectImports(file, sf),
           strings: collectStrings(file, sf) };
}

function main() {
  const files = process.argv.slice(2);
  const out = { files: [] };
  for (const file of files) {
    try {
      const content = fs.readFileSync(file, "utf-8");
      const { symbols, imports, strings } = collectSymbols(file, content);
      out.files.push({ file, symbols, imports, strings });
    } catch (e) {
      out.files.push({ file, error: String((e && e.message) || e) });
    }
  }
  process.stdout.write(JSON.stringify(out));
}

main();
