// Visual Markdown editor for the Notes tab (Milkdown), bundled into notesearch/ui/vendor/milkdown.js.
// Markdown stays the stored format: the editor loads Markdown and hands back Markdown.
import { Editor, rootCtx, defaultValueCtx, editorViewCtx, schemaCtx } from "@milkdown/kit/core";
import { commonmark, toggleStrongCommand, toggleEmphasisCommand, wrapInHeadingCommand, wrapInBulletListCommand,
  wrapInOrderedListCommand, toggleLinkCommand, insertImageCommand, toggleInlineCodeCommand, turnIntoTextCommand,
  wrapInBlockquoteCommand, createCodeBlockCommand, insertHrCommand, sinkListItemCommand, liftListItemCommand } from "@milkdown/kit/preset/commonmark";
import { gfm, toggleTaskListCommand, toggleStrikethroughCommand, insertTableCommand } from "@milkdown/kit/preset/gfm";
import { history } from "@milkdown/kit/plugin/history";
import { clipboard } from "@milkdown/kit/plugin/clipboard";
import { listener, listenerCtx } from "@milkdown/kit/plugin/listener";
import { upload, uploadConfig } from "@milkdown/kit/plugin/upload";
import { trailing } from "@milkdown/kit/plugin/trailing";
import { getMarkdown, replaceAll, callCommand } from "@milkdown/kit/utils";
import "@milkdown/kit/prose/view/style/prosemirror.css";
import "@milkdown/kit/prose/tables/style/tables.css";
import "@milkdown/kit/prose/gapcursor/style/gapcursor.css";

const COMMANDS = {
  bold: toggleStrongCommand, italic: toggleEmphasisCommand, code: toggleInlineCodeCommand, strike: toggleStrikethroughCommand,
  heading: wrapInHeadingCommand, paragraph: turnIntoTextCommand, bullet: wrapInBulletListCommand,
  ordered: wrapInOrderedListCommand, todo: toggleTaskListCommand, link: toggleLinkCommand, image: insertImageCommand,
  table: insertTableCommand, quote: wrapInBlockquoteCommand, codeblock: createCodeBlockCommand, divider: insertHrCommand,
  indent: sinkListItemCommand, outdent: liftListItemCommand,
};

/** create({ root, value, onChange(markdown), onUpload(file) -> Promise<{ href, name, image }> }) */
export async function create({ root, value = "", onChange = () => {}, onUpload = null }) {
  let quiet = false;  // set() replaces the text without counting as an edit
  const editor = await Editor.make()
    .config(ctx => {
      ctx.set(rootCtx, root);
      ctx.set(defaultValueCtx, value);
      ctx.get(listenerCtx).markdownUpdated((_ctx, markdown, prev) => { if (!quiet && markdown !== prev) onChange(markdown); });
      if (onUpload) {
        ctx.update(uploadConfig.key, cfg => ({
          ...cfg,
          enableHtmlFileUploader: true,
          uploader: async (files, schema) => {
            const nodes = [];
            for (const file of Array.from(files)) {
              const r = await onUpload(file);
              if (!r) continue;
              if (r.image) nodes.push(schema.nodes.image.createAndFill({ src: r.href, alt: r.name }));
              else nodes.push(schema.text(r.name, [schema.marks.link.create({ href: r.href })]));
            }
            return nodes;
          },
        }));
      }
    })
    .use(commonmark).use(gfm).use(history).use(clipboard).use(listener).use(trailing).use(upload)
    .create();
  // to-do items: a click on the box (drawn by CSS before the item) ticks or unticks it
  root.addEventListener("mousedown", e => {
    const li = e.target.closest && e.target.closest('li[data-item-type="task"]');
    if (!li || e.offsetX > 26 || e.target !== li) return;
    e.preventDefault();
    editor.action(ctx => {
      const view = ctx.get(editorViewCtx);
      const $pos = view.state.doc.resolve(view.posAtDOM(li, 0));
      for (let d = $pos.depth; d > 0; d--) {
        const node = $pos.node(d);
        if (node.type.name === "list_item" && node.attrs.checked != null) {
          view.dispatch(view.state.tr.setNodeMarkup($pos.before(d), undefined, { ...node.attrs, checked: !node.attrs.checked }));
          return;
        }
      }
    });
  });
  return {
    get: () => editor.action(getMarkdown()),
    set: markdown => { quiet = true; try { editor.action(replaceAll(markdown)); } finally { quiet = false; } },
    run: (name, payload) => editor.action(callCommand(COMMANDS[name].key, payload)),
    focus: () => editor.action(ctx => ctx.get(editorViewCtx).focus()),
    insertText: text => editor.action(ctx => { const view = ctx.get(editorViewCtx); view.dispatch(view.state.tr.insertText(text)); }),
    insertFiles: async files => {  // the toolbar's file button
      if (!onUpload) return;
      for (const file of Array.from(files)) {
        const r = await onUpload(file);
        if (!r) continue;
        editor.action(ctx => {
          const view = ctx.get(editorViewCtx), schema = ctx.get(schemaCtx);
          const node = r.image ? schema.nodes.image.createAndFill({ src: r.href, alt: r.name })
            : schema.text(r.name, [schema.marks.link.create({ href: r.href })]);
          view.dispatch(view.state.tr.replaceSelectionWith(node, false));
        });
      }
    },
    destroy: () => editor.destroy(),
  };
}
