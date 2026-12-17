function mailsubject(subject)
% Mail an operator alert. Recipients come from the environment, so no
% addresses live in the code: MUR_MAIL_TO (comma list, required to send)
% and MUR_MAIL_CC (optional). With MUR_MAIL_TO unset this only prints the
% subject, which is what a container without sendmail should do anyway.
tolist=getenv('MUR_MAIL_TO');
cclist=getenv('MUR_MAIL_CC');
if isempty(tolist)
  fprintf('mailsubject (MUR_MAIL_TO unset, not mailed): %s\n',subject);
  return
end

% write mail text:
f=fopen('mail.txt','w');
fprintf(f,'From: MUR_PRODUCTION_\n');
fprintf(f,'To: %s\n',tolist);
if ~isempty(cclist)
  fprintf(f,'Cc: %s\n',cclist);
end
fprintf(f,'Subject: %s\n\n',subject);

fprintf(f,'Local time by matlab was %s\n',datestr(now));
fclose(f);

% send mail:
eval(sprintf('! /usr/sbin/sendmail -t < mail.txt'));
