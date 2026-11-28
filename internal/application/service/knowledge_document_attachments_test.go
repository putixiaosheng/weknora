package service

import (
	"context"
	"fmt"
	"io"
	"strings"
	"testing"

	"github.com/Tencent/WeKnora/internal/application/service/file"
	"github.com/Tencent/WeKnora/internal/types"
	"github.com/stretchr/testify/require"
)

func TestDocumentAttachmentReparseAndRelease(t *testing.T) {
	ctx := context.Background()
	catalog, _ := newResourceCatalogForTest(t)
	files := file.NewResourceCatalogFileService(file.NewLocalFileService(t.TempDir(), ""), catalog)
	s := &knowledgeService{fileSvc: files, resourceCatalog: catalog}
	knowledge := &types.Knowledge{ID: "email", TenantID: 7}

	parse := func() (*types.ReadResult, []string) {
		doc := &types.ReadResult{}
		for i := 1; i <= 4; i++ {
			id := fmt.Sprintf("%032x-%d", 1, i)
			doc.Files = append(doc.Files, types.DocumentFile{
				PartID: id, Filename: "AttachedImage", MimeType: "image/png", Inline: true, Data: []byte{byte(i)},
			})
			doc.MarkdownContent += fmt.Sprintf("- [AttachedImage（%d）](eml-file://%s)\n", i, id)
		}
		doc.MarkdownContent += "- [missing](eml-file://00000000000000000000000000000001-5)\n"
		return doc, s.storeDocumentAttachments(ctx, nil, knowledge, doc).previous
	}

	first, previous := parse()
	require.Empty(t, previous)
	require.Empty(t, first.Files)
	require.Contains(t, first.MarkdownContent, "- missing（文件内容不可用）")
	require.NotContains(t, first.MarkdownContent, "eml-file://")
	rows := strings.Split(first.MarkdownContent, "\n")
	refs := make([]string, 4)
	for _, i := range []int{3, 1, 4, 2} {
		_, suffix, ok := strings.Cut(rows[i-1], "](")
		require.True(t, ok)
		ref := strings.TrimSuffix(suffix, ")")
		refs[i-1] = ref
		resource, err := catalog.Resolve(ctx, ref)
		require.NoError(t, err)
		require.Equal(t, "AttachedImage", resource.OriginalName)
		require.Equal(t, "image/png", resource.MimeType)
		require.Error(t, catalog.Bind(ctx, ref, types.ResourceOwnerKnowledge, "other", types.ResourceRelationAttachment))
		_, err = catalog.CreateAccessGrant(ctx, ref, 0)
		require.Error(t, err)
		reader, err := files.GetFile(ctx, ref)
		require.NoError(t, err)
		data, err := io.ReadAll(reader)
		require.NoError(t, err)
		require.NoError(t, reader.Close())
		require.Equal(t, []byte{byte(i)}, data)
	}
	require.Len(t, emlStoredFileRow.FindAllString(first.MarkdownContent, -1), 4)

	second, previous := parse()
	require.ElementsMatch(t, refs, previous)
	s.releaseDocumentAttachments(ctx, nil, knowledge.ID, previous)
	for _, ref := range previous {
		require.NotContains(t, second.MarkdownContent, ref)
		_, err := files.GetFile(ctx, ref)
		require.Error(t, err)
	}
	current := mergeKnowledgeReleaseURLs(ctx, catalog, []string{knowledge.ID}, nil)
	require.Len(t, current, 4)
	deleteExtractedImages(ctx, files, knowledgeResourceOwners(catalog, knowledge.ID), current)
	remaining := mergeKnowledgeReleaseURLs(ctx, catalog, []string{knowledge.ID}, nil)
	require.Empty(t, remaining)
}
