# pay-api CORS allow-list

pay-api only sends back the CORS header for origins on this list. anything else gets nothing, error responses included.

the lists live in 1password at `op://relationship/{env}/pay-api/CORS_ORIGINS`. comma separated, no spaces, no trailing slashes. anything starting with `^` is treated as a regex, everything else has to match exactly. if the value is empty, every origin gets blocked, so don't deploy an env with it empty.

current lists (dec 1 2026):

**prod**
- `^https://([a-z0-9-]+[.])*bcregistry[.]gov[.]bc[.]ca$` (all the bc registries apps)
- `^https://([a-z0-9-]+[.])*shorttermrental[.]registry[.]gov[.]bc[.]ca$` (strr apps)
- `https://strr-hosts-prod.web.app`
- `https://strr-platform-prod.web.app`
- `https://strr-examiner-prod.web.app`
- `https://strr-strata-hotel-prod.web.app`
- `https://bcregistry-bor-prod.web.app`
- `https://www.bcregistry.ca`
- `https://ewills.vs.gov.bc.ca`
- `https://assessmentreportsonline.bcassessment.ca`

**sandbox**
- `^https://sandbox([.][a-z0-9-]+)*[.]bcregistry[.]gov[.]bc[.]ca$`
- `^https://sandbox([.][a-z0-9-]+)*[.]shorttermrental[.]registry[.]gov[.]bc[.]ca$`

**test** (strr uat points here too)
- `^https://test([.][a-z0-9-]+)*[.]bcregistry[.]gov[.]bc[.]ca$`
- `^https://(test|uat)([.][a-z0-9-]+)*[.]shorttermrental[.]registry[.]gov[.]bc[.]ca$`
- strr web.app urls for test and uat (hosts, platform, examiner, strata-hotel, ui)
- `https://documents-ui-test.web.app`
- `https://bcregistry-btr-test.web.app`
- `https://bcregistry-bor-test.web.app`
- `https://test.bcregistry.ca`
- `https://www.bcregistry.daxiom.ca`
- `^https://assessmentreportsonline-(dev|staging|test)[.]bcassessment[.]ca$`
- `^https://ewills-(dev|uat)[.]vs[.]gov[.]bc[.]ca$`

**dev**
- `^https://dev([.][a-z0-9-]+)*[.]bcregistry[.]gov[.]bc[.]ca$`
- `^https://dev([.][a-z0-9-]+)*[.]shorttermrental[.]registry[.]gov[.]bc[.]ca$`
- strr web.app urls for dev (hosts, platform, examiner, strata-hotel, ui)
- `https://documents-ui-dev.web.app`
- `https://bcregistry-btr-dev.web.app`
- `https://bcregistry-bor-dev.web.app`
- `https://dev.bcregistry.ca`
- `https://www.bcregistry.daxiom.ca`
- `^https://assessmentreportsonline-(dev|test)[.]bcassessment[.]ca$`
- `http://dev.vs.gov.bc.ca`

## adding a new origin

if it's under bcregistry.gov.bc.ca or shorttermrental.registry.gov.bc.ca it's already covered. otherwise add the exact origin (just scheme + host, no path) to that env's value in 1password, redeploy pay-api, and check it with:

```
curl -si -X OPTIONS <pay-api-url>/api/v1/fees/BC/BCINC -H "Origin: <origin>" -H "Access-Control-Request-Method: GET" | grep -i access-control-allow-origin
```

then update this page. please don't add `*`, run.app urls, or regexes without `^` and `$`
