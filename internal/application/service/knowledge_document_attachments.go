package service

import (
	"context"
	"path"
	"regexp"
	"strings"
	"unicode"

	"github.com/Tencent/WeKnora/internal/application/service/file"
	"github.com/Tencent/WeKnora/internal/logger"
	"github.com/Tencent/WeKnora/internal/types"
)

type documentAttachmentWriter interface {
	SaveDocumentAttachment(context.Context, uint64, string, types.DocumentFile) (string, error)
}

type documentAttachmentLookup interface {
	ListDocumentAttachmentReferences(context.Context, string) ([]string, error)
}

type documentAttachmentUpdate struct {
	previous  []string
	created   []string
	published bool
}

// Replace complete rows emitted by the EML parser, including those whose
// transfer/storage failed. A nonce in the part ID keeps mail body text from
// impersonating a generated file row.
var emlFileRow = regexp.MustCompile(`(?m)^- \[(.*)\]\(eml-file://([a-f0-9]{32}-[0-9]+)\)$`)

var emlStoredFileRow = regexp.MustCompile(`(?m)^- \[(.*)\]\(resource://[A-Za-z0-9_-]{22}\)$`)

func (s *knowledgeService) storeDocumentAttachments(
	ctx context.Context, kb *types.KnowledgeBase, knowledge *types.Knowledge, result *types.ReadResult,
) *documentAttachmentUpdate {
	update := &documentAttachmentUpdate{}
	lookup, _ := s.resourceCatalog.(documentAttachmentLookup)
	// Snapshot before creating any bindings. Later parse attempts have their
	// own refs and must never be included in this attempt's cleanup.
	if lookup != nil {
		previous, err := lookup.ListDocumentAttachmentReferences(ctx, knowledge.ID)
		if err != nil {
			logger.Warnf(ctx, "List attachments for knowledge %s: %v", knowledge.ID, err)
		} else {
			update.previous = previous
		}
	}

	refs := make(map[string]string, len(result.Files))
	if len(result.Files) > 0 && !s.currentAttemptSuperseded(ctx, knowledge.ID) {
		svc := s.resolveFileService(ctx, kb)
		writer, ok := svc.(documentAttachmentWriter)
		if !ok {
			writer, _ = file.NewResourceCatalogFileService(svc, s.resourceCatalog).(documentAttachmentWriter)
		}
		for _, part := range result.Files {
			if part.Data == nil || writer == nil {
				continue
			}
			part.Filename = documentAttachmentFilename(part.Filename)
			ref, err := writer.SaveDocumentAttachment(ctx, knowledge.TenantID, knowledge.ID, part)
			if err != nil {
				logger.Warnf(ctx, "Store attachment for knowledge %s: %v", knowledge.ID, err)
				continue
			}
			refs[part.PartID] = ref
			update.created = append(update.created, ref)
		}
	}
	result.MarkdownContent = emlFileRow.ReplaceAllStringFunc(result.MarkdownContent, func(row string) string {
		fields := emlFileRow.FindStringSubmatch(row)
		if ref, ok := refs[fields[2]]; ok {
			return "- [" + fields[1] + "](" + ref + ")"
		}
		return "- " + fields[1] + "（文件内容不可用）"
	})
	result.Files = nil
	return update
}

func documentAttachmentFilename(name string) string {
	name = path.Base(strings.ReplaceAll(name, "\\", "/"))
	name = strings.TrimSpace(strings.Map(func(r rune) rune {
		if unicode.IsControl(r) {
			return -1
		}
		return r
	}, name))
	runes := []rune(name)
	if len(runes) > 255 {
		name = string(runes[:255])
	}
	if name == "" || name == "." || name == ".." || name == "/" {
		return "attachment"
	}
	return name
}

func (s *knowledgeService) releaseDocumentAttachments(
	ctx context.Context, kb *types.KnowledgeBase, knowledgeID string, refs []string,
) {
	releaser := knowledgeResourceOwners(s.resourceCatalog, knowledgeID)
	for _, ref := range refs {
		svc := s.resolveFileServiceForPath(ctx, kb, ref)
		if svc != nil && releaser.deletable(ctx, ref) {
			if err := svc.DeleteFile(ctx, ref); err != nil {
				logger.Warnf(ctx, "Delete attachment for knowledge %s: %v", knowledgeID, err)
			}
		}
	}
}
