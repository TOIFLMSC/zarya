-- One-time opt-in for the owner's existing approved groups. Later choices persist.
UPDATE group_behavior SET mode='live',version=version+1
WHERE mode!='live' AND EXISTS (
    SELECT 1 FROM telegram_access a WHERE a.bot_id=group_behavior.bot_id
    AND a.subject_id=group_behavior.chat_id AND a.scope='group' AND a.state='approved'
    AND a.member_state NOT IN ('left','kicked','migrated')
);
