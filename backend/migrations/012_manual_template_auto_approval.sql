-- Manual templates no longer need an operator review: only AI-drafted ones do.
-- Approve the manual templates still sitting in the review queue so the library
-- matches the new rule. The earlier PENDING row is kept; the approval is added
-- as a new review entry (no reviewer, because no human reviewed it).
INSERT INTO template_reviews (template_id, status, reviewed_by, comments)
SELECT t.template_id, 'APPROVED', NULL, 'Manual template - review not required.'
  FROM workflow_templates t
 WHERE t.origin = 'MANUAL'
   AND COALESCE(
         (
           SELECT r.status
             FROM template_reviews r
            WHERE r.template_id = t.template_id
            ORDER BY r.created_at DESC, r.review_id DESC
            LIMIT 1
         ),
         'PENDING'
       ) = 'PENDING';
