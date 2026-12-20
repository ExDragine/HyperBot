import { A2uiSurface, createComponentImplementation, type ReactCatalogComponent } from "@a2ui/react";
import { Catalog, MessageProcessor, STRICT_VALIDATION } from "@a2ui/web_core";
import { Fragment } from "react";
import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";
import catalogDocument from "./catalogs/message-v1.json";
import { Header, ItemContent, MessageBoundary, MessageComponent } from "./message-ui";
import type { MessageNode, Renderers } from "./message-types";
import type { UIItem } from "./message-schema";

type LocalAsset = { rendered?: string } & Record<string, unknown>;
type ComponentProps = {
  children?: (string | { id: string; basePath: string })[];
  tag?: "ul" | "ol" | "li" | "blockquote";
  start?: number;
  text?: string;
  [key: string]: unknown;
};
const contract = Catalog.fromJson(catalogDocument, "1.0");

export function renderSurface(host: HTMLElement, renderers: Renderers) {
  const { message, assets } = JSON.parse(host.dataset.payload!);
  host.removeAttribute("data-payload");
  const local: Record<string, LocalAsset> = assets;
  const entries = Array.from(contract.components, ([name, api]) =>
    createComponentImplementation(api, ({ props: rawProps, buildChild, context }) => {
      // A2UI 0.17's React helper exposes unknown props with Zod 4's types.
      // The catalog schema is the source of truth for these component fields.
      const props = rawProps as ComponentProps;
      const id = context.componentModel.id;
      const asset = local[id];
      const references: (string | { id: string; basePath: string })[] = props.children ?? [];
      const children = references.map(ref => {
        const { id, basePath } = typeof ref === "string" ? { id: ref, basePath: undefined } : ref;
        return <Fragment key={id}>{buildChild(id, basePath)}</Fragment>;
      });
      switch (name) {
        case "Message":
          return <>{children}</>;
        case "Document":
          return <div className="md-rich-block md-ui-document" data-message-engine="a2ui">
            <Header config={props as { title?: string; description?: string; eyebrow?: string }} document />{children}
          </div>;
        case "DataPanel":
          return <div className="md-rich-block">{children}</div>;
        case "MarkdownGroup": {
          const Tag = props.tag as "ul" | "ol" | "li" | "blockquote";
          return <Tag start={props.start}>{children}</Tag>;
        }
        case "Markdown":
        case "Prose":
          // Markup is supplied exclusively by the local Python Markdown parser.
          return asset?.rendered !== undefined
            ? <div className={name === "Prose" ? "md-ui-prose" : "md-markdown-fragment"}
                dangerouslySetInnerHTML={{ __html: asset.rendered }} />
            : <div>{props.text}</div>;
        case "Steps":
          return <ol className="md-ui-steps">{children.map((child, i) =>
            <li key={child.key} className="md-ui-item">
              <span className="md-ui-step-number">{i + 1}</span><div className="md-ui-item-content">{child}</div>
            </li>)}</ol>;
        case "Item":
          return <ItemContent item={props as UIItem} />;
        default: {
          const config = { ...props, ...asset, type: name.toLowerCase() } as MessageNode;
          return <MessageComponent config={config} renderers={renderers}>{children}</MessageComponent>;
        }
      }
    })
  );
  const catalog = new Catalog<ReactCatalogComponent>(contract.id, "1.0", entries);
  const processor = new MessageProcessor([catalog], undefined, { version: "1.0", validationConfig: STRICT_VALIDATION });
  const errors = processor.processMessagesWithErrors(message);
  if (errors.length) throw new Error(JSON.stringify(errors.map(e => e.error)));
  const surface = processor.model.surfacesMap.get(message.createSurface.surfaceId);
  if (!surface) throw new Error("Missing A2UI message surface");
  const root = createRoot(host);
  flushSync(() => root.render(
    <MessageBoundary onError={renderers.onError}><A2uiSurface surface={surface} /></MessageBoundary>
  ));
}
