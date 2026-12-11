/**
 * TypeScript-AST-backed JS function extractor shared by Node contract scripts.
 * Uses ts.createSourceFile so strings, template literals (`${...}`), comments,
 * regex literals (e.g. /"/g), and expression-bodied arrows are parsed accurately.
 */

import ts from "typescript";

function collectFunctionMatches(node, name, sourceFile, matches) {
  if (ts.isFunctionDeclaration(node) && node.name && node.name.text === name) {
    matches.push({ kind: "declaration", node });
  } else if (ts.isVariableStatement(node)) {
    for (const decl of node.declarationList.declarations) {
      if (
        ts.isIdentifier(decl.name) &&
        decl.name.text === name &&
        decl.initializer &&
        (ts.isArrowFunction(decl.initializer) ||
          ts.isFunctionExpression(decl.initializer))
      ) {
        matches.push({ kind: "variable", stmt: node, init: decl.initializer });
      }
    }
  }
  ts.forEachChild(node, (child) =>
    collectFunctionMatches(child, name, sourceFile, matches),
  );
}

export function extractFunction(source, name, sourcePath, options = {}) {
  const sourceFile = ts.createSourceFile(
    sourcePath || "source.js",
    source,
    ts.ScriptTarget.Latest,
    true,
    ts.ScriptKind.JS,
  );
  const matches = [];
  collectFunctionMatches(sourceFile, name, sourceFile, matches);

  if (matches.length === 0) {
    throw new Error(`${sourcePath} no longer defines ${name}()`);
  }

  const match = matches[0];
  if (match.kind === "declaration") {
    const fn = match.node;
    if (!fn.body) {
      throw new Error(`${sourcePath} has no body for ${name}()`);
    }
    let sliceStart;
    if (options.includeModifiers) {
      const start = fn.getStart(sourceFile);
      sliceStart = source.lastIndexOf("\n", start) + 1;
    } else {
      const fnKeyword = fn
        .getChildren(sourceFile)
        .find((child) => child.kind === ts.SyntaxKind.FunctionKeyword);
      sliceStart = fnKeyword
        ? fnKeyword.getStart(sourceFile)
        : fn.getStart(sourceFile);
    }
    return source.slice(sliceStart, fn.end);
  }

  const start = options.includeModifiers
    ? source.lastIndexOf("\n", match.stmt.getStart(sourceFile)) + 1
    : match.stmt.getStart(sourceFile);
  return source.slice(start, match.stmt.end);
}
