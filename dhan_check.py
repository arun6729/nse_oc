import requests
token = "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzUxMiJ9.eyJ1c2VyUmVnaW9uIjoiUjEiLCJpc3MiOiJkaGFuIiwicGFydG5lcklkIjoiIiwiZXhwIjoxNzk4NTMyNjE0LCJpYXQiOjE3OTg0NDYyMTQsInRva2VuQ29uc3VtZXJUeXBlIjoiU0VMRiIsIndlYmhvb2tVcmwiOiIiLCJkaGFuQ2xpZW50SWQiOiIxMTEyMDgyMTYxIn0.YvRNkbcYrFgl1MdS2atKPKSAAfjcEXk0zP4r0TgGR_1rTaQUo9e0F-H-ljIfCB9Py_XXTbDh3UNHyC3W89ELDg"
r = requests.get("https://api.dhan.co/v2/profile",
                 headers={"access-token": token}, timeout=15)
print(r.status_code, r.text)