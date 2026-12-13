// SPDX-License-Identifier: Elastic-2.0
// Copyright (c) 2026 ClaymoreLab
import { Suspense, createElement, lazy, memo, type ComponentProps } from 'react';
import { DerivedMediaNode } from './DerivedMediaNode';
import { HtmlArtifactNode } from '@/features/html-artifacts/HtmlArtifactNode';
import type { NodeTypes } from '@xyflow/react';

import { withLodShell } from './LodShellNode';
import { AudioNode } from './AudioNode';
import { BeatContextNode } from './BeatContextNode';
import { GroupNode } from './GroupNode';
import { ImageEditNode } from './ImageEditNode';
import { ImageGenNode } from './ImageGenNode';
import { ImageNode } from './ImageNode';
import type { Pano360ViewerNode as Pano360ViewerNodeImpl } from './Pano360ViewerNode';
import { PrevizNode } from './PrevizNode';
import { ScriptNode } from './ScriptNode';
import { SkillNode } from './SkillNode';
import { StoryboardGenNode } from './StoryboardGenNode';
import { StoryboardNode } from './StoryboardNode';
import { StyleNode } from './StyleNode';
import { TextAnnotationNode } from './TextAnnotationNode';
import { ThreeDWorldNode } from './ThreeDWorldNode';
import { UploadNode } from './UploadNode';
import { VideoBreakdownNode } from './VideoBreakdownNode';
import { VideoComposeNode } from './VideoComposeNode';
import { VideoNode } from './VideoNode';
import { VideoStoryNode } from './VideoStoryNode';

// 360° 全景查看器依赖 @photo-sphere-viewer/core + three@0.179，仅画布上真正挂载该节点时才拉取。
const LazyPano360ViewerNode = lazy(() =>
  import('./Pano360ViewerNode').then((mod) => ({ default: mod.Pano360ViewerNode })),
);

const Pano360ViewerNode = memo((props: ComponentProps<typeof Pano360ViewerNodeImpl>) =>
  createElement(
    Suspense,
    {
      fallback: createElement(
        'div',
        {
          className:
            'flex h-[540px] w-[900px] items-center justify-center rounded-[14px] border border-white/10 bg-[#15161d]',
        },
        createElement('div', {
          className:
            'h-6 w-6 animate-spin rounded-full border-2 border-accent border-t-transparent',
        }),
      ),
    },
    createElement(LazyPano360ViewerNode, props),
  ),
);
Pano360ViewerNode.displayName = 'Pano360ViewerNode';

// 全部经 withLodShell 包装：低缩放档渲染轻量外壳（豁免类型在包装器内部判断，
// 保持这张表均质）。包装发生在模块加载期，引用稳定，不会造成节点重挂。
export const nodeTypes: NodeTypes = {
  vectorSvgNode: DerivedMediaNode,
  animatedGifNode: DerivedMediaNode,
  htmlArtifactNode: HtmlArtifactNode,
  audioNode: withLodShell('audioNode', AudioNode),
  beatContextNode: withLodShell('beatContextNode', BeatContextNode),
  exportImageNode: withLodShell('exportImageNode', ImageNode),
  groupNode: withLodShell('groupNode', GroupNode),
  imageGenNode: withLodShell('imageGenNode', ImageGenNode),
  imageNode: withLodShell('imageNode', ImageEditNode),
  pano360ViewerNode: withLodShell('pano360ViewerNode', Pano360ViewerNode),
  previzNode: withLodShell('previzNode', PrevizNode),
  scriptNode: withLodShell('scriptNode', ScriptNode),
  skillNode: withLodShell('skillNode', SkillNode),
  storyboardGenNode: withLodShell('storyboardGenNode', StoryboardGenNode),
  storyboardNode: withLodShell('storyboardNode', StoryboardNode),
  styleNode: withLodShell('styleNode', StyleNode),
  textAnnotationNode: withLodShell('textAnnotationNode', TextAnnotationNode),
  threeDWorldNode: withLodShell('threeDWorldNode', ThreeDWorldNode),
  uploadNode: withLodShell('uploadNode', UploadNode),
  videoBreakdownNode: withLodShell('videoBreakdownNode', VideoBreakdownNode),
  videoComposeNode: withLodShell('videoComposeNode', VideoComposeNode),
  videoNode: withLodShell('videoNode', VideoNode),
  videoStoryNode: withLodShell('videoStoryNode', VideoStoryNode),
};

export { AudioNode, BeatContextNode, GroupNode, ImageEditNode, ImageGenNode, ImageNode, Pano360ViewerNode, PrevizNode, ScriptNode, SkillNode, StoryboardGenNode, StoryboardNode, StyleNode, TextAnnotationNode, ThreeDWorldNode, UploadNode, VideoBreakdownNode, VideoComposeNode, VideoNode, VideoStoryNode };
